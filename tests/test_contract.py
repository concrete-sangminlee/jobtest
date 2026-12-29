"""사용자가 바로 알아챌 동작 중 다른 테스트가 확인하지 않던 것."""
import json
import os
import re
import subprocess
from importlib.metadata import requires
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from packaging.requirements import Requirement
from test_delivery import A, B, HTTPResp, Resp, env, job, list_html, no_sleep_and_fresh_breaker  # noqa: F401
from test_resilience import persist_script

import scraper

ROOT = Path(__file__).parent.parent


@pytest.mark.parametrize("key", ["", "k"])
def test_requests_go_to_the_right_pages(monkeypatch, key):
    monkeypatch.setenv("SCRAPER_API_KEY", key)
    asked = []
    monkeypatch.setattr(scraper.requests, "get",
                        lambda url, **k: asked.append(url) or HTTPResp(200, list_html([(1, "26.11.12")])))
    scraper.fetch_page()
    listing = parse_qs(urlsplit(asked[0]).query)["url"][0] if key else asked[0]
    assert listing == "https://hibrain.net/recruitment/recruits?listType=D3NEW&pagesize=50&sortType=SORTDTM"
    scraper.fetch_job_detail("7")
    assert asked[1] == "https://hibrain.net/recruitment/recruits/7"


def test_title_links_to_the_posting(env):  # noqa: F811
    env.site["jobs"] = [job(1)]
    env.run()
    assert "<https://hibrain.net/recruitment/recruits/1|공고 1>" in json.dumps(env.slack.posts, ensure_ascii=False)


def test_include_filter_checks_title_and_details(env, monkeypatch):  # noqa: F811
    detail = {"1": {"org": "KAIST"}, "2": {"industry": "대학"}, "3": {"employment_type": "교수"}}
    real = scraper.enrich_jobs
    monkeypatch.setattr(scraper, "ENRICH", True)
    monkeypatch.setattr(scraper, "enrich_jobs", lambda jobs: real(jobs, fetcher=lambda i: detail.get(i, {})))
    monkeypatch.setenv("JOB_INCLUDE_KEYWORDS", "kaist, 대학,교수,급구")
    env.site["jobs"] = [job(i) for i in (1, 2, 3, 4)] + [job(5, title="급구")]
    env.run()
    assert sorted(env.slack.ids_to(A)) == ["1", "2", "3", "5"] and "4" in env.seen()


def test_a_bad_payload_does_not_throw_the_queue_away(env):  # noqa: F811
    env.site["jobs"] = [job(i) for i in range(1, 101)]
    env.slack.script[A] = lambda _msg: Resp(400, "invalid_blocks")
    assert env.run() == 1
    assert len(env.seen()) == 3 and len(env.slack.posts) == 4


def test_persist_step_commits_every_state_file_but_no_broken_one(tmp_path):
    names = [getattr(scraper, n).name for n in ("SEEN_FILE", "TRACKED_FILE", "OUTBOX_FILE", "HEALTH_FILE")]
    remote, work = tmp_path / "r.git", tmp_path / "w"

    def run(*cmd, cwd=tmp_path, **kw):
        return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, **kw)

    run("git", "init", "-q", "--bare", "-b", "main", str(remote))
    run("git", "clone", "-q", str(remote), str(work))
    run("git", "checkout", "-q", "-B", "main", cwd=work)
    step = dict(cwd=work, env={**os.environ, "GITHUB_REF_NAME": "main"})
    for n in names:
        (work / n).write_text("{}")
    assert run("bash", "-c", persist_script(), **step).returncode == 0
    assert run("git", "ls-tree", "--name-only", "main", cwd=remote).stdout.split() == sorted(names)
    (work / names[2]).write_text('{"half')
    assert run("bash", "-c", persist_script(), **step).returncode == 1
    assert run("git", "show", f"main:{names[2]}", cwd=remote).stdout == "{}"


def test_readme_defaults_match_the_code():
    readme, code = (ROOT / "README.md").read_text(encoding="utf-8"), (ROOT / "scraper.py").read_text(encoding="utf-8")
    documented = {}
    for names, values in re.findall(r"^\| (`[A-Z_`/ ]+`) \| ([^|]+) \|", readme, re.M):
        documented.update(zip(re.findall(r"[A-Z_]+", names), re.findall(r"\d+|true|false", values), strict=False))
    actual = dict(re.findall(r'_env_(?:int|bool)\("(\w+)", (\w+)\)', code))
    assert {k: documented.get(k) for k in actual} == {k: v.lower() for k, v in actual.items()}


def test_long_running_posting_is_not_announced_again(env, monkeypatch):
    """목록에 계속 있는 오래된 공고가 기록 상한에 밀려 잊히면 신규로 다시 나간다."""
    monkeypatch.setattr(scraper, "MAX_SEEN", 10)
    seen = ["7"] + [str(i) for i in range(100, 109)]
    (env.dir / "seen_jobs.json").write_text(json.dumps(seen))
    env.site["jobs"] = [job(7)]
    env.run()                                                         # 새 공고가 없어도 순서는 저장된다
    assert env.seen() == seen[1:] + ["7"]
    for i in range(200, 230):                                         # 상한을 여러 번 돌 만큼
        env.site["jobs"] = [job(7), job(i)]
        env.run()
    assert "7" not in env.slack.ids_to(A) and len(set(env.seen())) == 10
    before = env.seen()
    env.site["error"] = "차단"
    env.run()
    assert env.seen() == before


def test_outage_alert_tells_readers_where_to_look(env):
    from test_delivery import seed_health
    seed_health(env, 50)
    env.site["error"] = "403"
    env.run()
    [alert] = [json.dumps(m, ensure_ascii=False) for _, m in env.slack.posts]
    assert "<https://hibrain.net/recruitment/recruits?listType=D3NEW|" in alert and "올라왔다가 마감되는 공고는 보내지 못합니다" in alert
    env.slack.posts.clear()
    env.site["error"] = None
    env.site["jobs"] = [job(1)]
    env.run()
    assert "보내지 못합니다" not in json.dumps(env.slack.posts, ensure_ascii=False)


def test_dry_run_previews_what_live_would_send(env, monkeypatch, capsys):
    monkeypatch.setenv("JOB_INCLUDE_KEYWORDS", "교수")
    monkeypatch.setenv("JOB_EXCLUDE_KEYWORDS", "비전임")
    env.site["jobs"] = [job(1, title="교수 초빙"), job(2, title="직원 모집"), job(4, title="비전임교수 모집"),
                        job(3, title="지난 교수 초빙", end_date="26.11.01", d_day=-11)]
    assert env.run("--mode", "dry-run") == 0
    out = capsys.readouterr().out
    assert "교수 초빙" in out and "직원 모집" not in out and "지난 교수" not in out and "비전임" not in out
    assert "3건 제외" in out
    assert env.slack.posts == [] and not list(env.dir.iterdir())


@pytest.mark.parametrize("reply, code", [(Resp(200, "ok"), 0), (Resp(404, "no_service"), 1)])
def test_webhook_can_be_checked_while_the_site_is_blocking(env, capsys, reply, code):
    env.site["error"] = "사이트가 접속을 거부함(403)."
    env.slack.script[A] = [reply]
    assert env.run("--mode", "test-message") == code
    [(_, message)] = env.slack.posts
    assert "예시 공고 (실제 공고가 아닙니다)" in json.dumps(message, ensure_ascii=False)
    assert "공고 수집 실패" in capsys.readouterr().out and not list(env.dir.iterdir())


def test_checking_two_webhooks_fails_if_either_is_dead(env, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", f"{A},{B}")
    env.slack.script[B] = [Resp(404, "no_service")]
    env.site["jobs"] = [job(i) for i in range(1, 31)]
    assert env.run("--mode", "test-message") == 1
    assert len(env.slack.ids_to(A)) == 20, "목록을 가져왔으면 실제 공고로 보내야 한다"


def test_everything_the_live_job_installs_is_pinned():
    """빠진 의존성은 실행 때마다 최신판이 설치된다. Dependabot도 적혀 있는 것만 갱신한다."""
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    pinned = {line.split("==")[0].lower() for line in lines if "==" in line}
    todo, needed = ["requests", "beautifulsoup4"], set()
    while todo:
        name = todo.pop()
        if name not in needed:
            needed.add(name)
            todo += [r.name.lower().replace("_", "-") for r in map(Requirement, requires(name) or [])
                     if not r.marker or r.marker.evaluate({"extra": ""})]
    assert needed == pinned
