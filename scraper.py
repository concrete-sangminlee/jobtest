import argparse
import hashlib
import json
import math
import os
import re
import threading
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from html import escape as html_escape, unescape
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import requests
from urllib3.exceptions import ProtocolError
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))

BASE_URL = "https://hibrain.net"
LIST_URL = f"{BASE_URL}/recruitment/recruits?listType=D3NEW&pagesize=50&sortType=SORTDTM"
DATA_DIR = Path(__file__).parent
SEEN_FILE = DATA_DIR / "seen_jobs.json"
TRACKED_FILE = DATA_DIR / "tracked_jobs.json"
OUTBOX_FILE = DATA_DIR / "outbox.json"     # 채널별 미전송 대기열
HEALTH_FILE = DATA_DIR / "health.json"     # 수집 연속 실패 기록 (무음 장애 방지)
# 하루 신규 약 100건 기준 약 50일치. 진행 중 목록에는 몇 달씩 열려 있는 공고도 있어, 너무 짧으면
# 기록에서 밀려난 공고가 끌어올려져 다시 보일 때 신규로 재알림된다.
MAX_SEEN = 5000


def _env_int(name: str, default: int) -> int:
    """환경변수를 정수로 읽되, 값이 없거나 잘못되면 기본값을 쓴다."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str) -> list[str]:
    """콤마로 구분된 환경변수를 소문자 키워드 목록으로 읽는다."""
    raw = os.environ.get(name, "")
    return [k.strip().lower() for k in raw.split(",") if k.strip()]


# 네트워크 튜닝 (환경변수로 재정의 가능)
MAX_ATTEMPTS = _env_int("FETCH_MAX_ATTEMPTS", 3)      # 각 방식당 최대 시도 횟수
BACKOFF_BASE = _env_int("FETCH_BACKOFF_BASE", 3)      # 재시도 대기(초) = BACKOFF_BASE * 시도횟수
SCRAPERAPI_TIMEOUT = _env_int("SCRAPERAPI_TIMEOUT", 70)  # ScraperAPI는 프록시/렌더링으로 느릴 수 있어 넉넉히
DIRECT_TIMEOUT = _env_int("DIRECT_TIMEOUT", 30)

# Slack 전송 튜닝
SLACK_TIMEOUT = _env_int("SLACK_TIMEOUT", 10)
SLACK_MAX_ATTEMPTS = _env_int("SLACK_MAX_ATTEMPTS", 3)   # 일시적 오류(429/5xx)에만 적용

# Slack 첨부 하나에 들어갈 수 있는 블록은 50개다. 머리말/구분선/꼬리말이
# 6개를 쓰므로 공고는 한 메시지에 최대 44건까지만 담을 수 있다.
SLACK_MAX_BLOCKS = 50
_MESSAGE_OVERHEAD_BLOCKS = 6
MAX_JOBS_PER_MESSAGE = SLACK_MAX_BLOCKS - _MESSAGE_OVERHEAD_BLOCKS

# 한 메시지에 담는 공고 수와 한 번에 보낼 최대 메시지 수.
# 상한을 넘긴 공고는 seen에 기록하지 않아 다음 주기에 다시 알림된다. (누락 방지)
JOBS_PER_MESSAGE = _env_int("JOBS_PER_MESSAGE", 20)
MAX_MESSAGES = _env_int("MAX_MESSAGES", 5)

# 상세 페이지 보강 (기관명/기관유형/직종/요약)
ENRICH = _env_bool("ENRICH", True)
# 사이트 robots.txt가 봇을 금지하므로 상세 요청은 적게, 천천히 한다.
ENRICH_WORKERS = _env_int("ENRICH_WORKERS", 3)
ENRICH_TIMEOUT = _env_int("ENRICH_TIMEOUT", 15)
ENRICH_MAX = _env_int("ENRICH_MAX", 30)
# 공고 정보 없는 상세 응답이 이만큼 쌓이면 차단으로 보고 보강을 멈춘다. (한두 건은 삭제된 공고일 수 있다)
ENRICH_EMPTY_LIMIT = _env_int("ENRICH_EMPTY_LIMIT", 3)

# 발송 대기열: 채널이 오래 죽어 있어도 대기열이 무한히 커지지 않게 한다.
OUTBOX_TTL_DAYS = _env_int("OUTBOX_TTL_DAYS", 3)
# 긴 공백 뒤에는 누락 보충분과 신규가 한꺼번에 들어온다(2026-12 실측: 9일 공백 ≈ 600건).
# 실행당 100건 × 하루 3회면 TTL(3일) 안에 다 나간다.
OUTBOX_MAX_PENDING = _env_int("OUTBOX_MAX_PENDING", 1000)

# 목록(D3NEW)은 최근 3일치만 보여준다. 마지막 성공 후 이보다 오래 지나면 그 사이 공고가
# 목록에서 빠져 영영 못 보게 된다. 그런 공백 뒤에는 진행 중 공고 목록(ING)을 몇 페이지
# 더 읽어 메운다. 이 사이트는 봇을 반기지 않으므로 상한을 두고 천천히 읽는다.
LIST_WINDOW_DAYS = 3
# 진행 중 목록은 1,100건 안팎(약 44페이지)이다. 상한에 닿으면 사실상 목록 전체를 읽은 것이다.
CATCHUP_MAX_PAGES = _env_int("CATCHUP_MAX_PAGES", 45)
CATCHUP_DELAY = _env_int("CATCHUP_DELAY", 2)
CATCHUP_PAGE_SIZE = 25   # ING 목록 한 페이지의 공고 수 (사이트 고정값)
# 진행 중 목록 맨 앞부분의 밀도는 3일 신규 목록과 거의 같다(2026-12 실측: 하루 약 110건 대 100건).
# 3일 목록 건수의 이 비율 지점에서 읽기 시작하면 3일 경계보다 조금 앞에서 시작한다.
CATCHUP_START_RATIO = 0.8
# 수집 단계 전체 제한(워크플로 12분) 안에 끝나도록 보충에 쓸 시간을 제한한다. 느린 응답이 이어지면
# 페이지당 최대 100초(ScraperAPI 70 + 직접 30)라 45페이지면 한 시간이 넘는다. 시간이 다 되면
# 차단과 같이 '끊김'으로 보고 다음 성공 때 이어서 메운다.
CATCHUP_TIME_BUDGET = _env_int("CATCHUP_TIME_BUDGET", 240)
RUN_SOFT_DEADLINE = 480   # 실행 시작부터 이 시간(초)이 지나면 보충을 더 시작하지 않는다
_RUN_STARTED = time.monotonic()

# 수집 감시. 이 사이트는 실행 환경(러너 IP)에 따라 간헐적으로 접속을 거부한다.
# 한두 번의 실패는 흔하므로 경고만 남기고, 마지막 성공 후 HEALTH_ALERT_HOURS가 지나면
# 실행을 실패로 표시하고 Slack에 경보를 보낸다. 이후에는 HEALTH_REALERT_HOURS마다 한 번만.
HEALTH_ALERT_HOURS = _env_int("HEALTH_ALERT_HOURS", 48)
HEALTH_REALERT_HOURS = _env_int("HEALTH_REALERT_HOURS", 24)
HEALTH_HISTORY = 30   # 최근 몇 번의 수집 결과를 기록할지

# 마감 임박 리마인더: 알림할 남은 일수 목록 (예: "3,1"). 비어 있으면 기능 꺼짐.
REMINDER_DAYS = sorted({int(d) for d in _env_list("REMINDER_DAYS") if d.isdigit()}, reverse=True)
TRACK_LIMIT = _env_int("TRACK_LIMIT", 1000)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}


def log(msg: str) -> None:
    """KST 타임스탬프가 붙은 구조적 로그."""
    print(f"[{datetime.now(KST):%H:%M:%S}] {msg}", flush=True)


def _in_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _gh_escape(text: str) -> str:
    """워크플로 명령 데이터 이스케이프. 줄바꿈이 있으면 명령이 잘린다."""
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def warn(text: str) -> None:
    """GitHub Actions 실행 요약에도 보이도록 경고를 남긴다."""
    if _in_actions():
        print(f"::warning::{_gh_escape(text)}", flush=True)
    else:
        print(f"⚠️  {text}", flush=True)


def error(text: str, title: str = "") -> None:
    """실행을 실패로 만드는 원인. Actions 요약 맨 위에 빨간 줄로 보인다."""
    if _in_actions():
        head = f"::error title={_gh_escape(title).replace(',', '%2C').replace(':', '%3A')}::" if title else "::error::"
        print(f"{head}{_gh_escape(text)}", flush=True)
    else:
        print(f"❌ {title + ': ' if title else ''}{text}", flush=True)


# --------------------------------------------------------------------------
# 상태 파일
# --------------------------------------------------------------------------

class StateError(RuntimeError):
    """seen_jobs.json을 믿을 수 없을 때. 대량 재알림 대신 실행을 멈춘다."""


# 실행 중 생긴 (치명적이지 않은) 상태 파일 문제. 실행 끝에 실패로 보고된다.
STATE_PROBLEMS: list[str] = []


def atomic_write_json(path: Path, data) -> None:
    """임시 파일에 쓰고 교체한다. 중간에 죽어도 반쯤 쓴 파일이 남지 않는다."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _read_json(path: Path, expected_type, what: str):
    """보조 상태 파일을 읽는다. 깨져 있으면 빈 상태로 진행하되 실행은 실패로 보고한다.

    (seen_jobs.json은 다르게 다룬다 — load_seen 참고)
    """
    if not path.exists():
        return expected_type()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        problem = f"{what}를 읽을 수 없어 빈 상태로 진행합니다 ({type(e).__name__})."
    else:
        if isinstance(data, expected_type):
            return data
        problem = f"{what}의 형식이 예상과 달라 빈 상태로 진행합니다 ({type(data).__name__})."
    warn(problem)
    STATE_PROBLEMS.append(problem)
    return expected_type()


def load_seen() -> list[str]:
    """이미 알린 공고 ID 목록.

    파일이 깨졌을 때 빈 목록으로 진행하면 목록의 모든 공고가 '신규'가 되어
    채널에 수백 건이 쏟아진다. 그래서 여기서는 실패를 숨기지 않고 실행을 멈춘다.
    """
    if not SEEN_FILE.exists():
        return []
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StateError(f"seen_jobs.json을 읽을 수 없습니다 ({type(e).__name__}).") from None
    if not isinstance(data, list):
        raise StateError(f"seen_jobs.json의 형식이 예상과 다릅니다 ({type(data).__name__}).")
    return [str(x) for x in data]


def save_seen(seen: list[str]) -> None:
    atomic_write_json(SEEN_FILE, seen[-MAX_SEEN:])


def refresh_seen(seen: list[str], jobs: list[dict]) -> None:
    """오래된 쪽 기록 중 지금 목록에 있는 ID를 뒤로 옮긴다.

    기록은 앞에서부터 버린다. 몇 달씩 열려 있는 공고는 목록에 계속 있어도 기록에서는 가장 오래된
    축이라, 옮겨 두지 않으면 MAX_SEEN을 넘는 순간 잊혀 다음 실행에서 신규로 다시 나간다.
    """
    listed = {j["id"] for j in jobs}
    stale = [i for i in seen[:-(MAX_SEEN // 2)] if i in listed]
    if stale:
        moved = set(stale)
        seen[:] = [i for i in seen if i not in moved] + stale
        save_seen(seen)   # 새 공고가 없는 실행에서도 순서를 남겨야 한다


def load_tracked() -> dict:
    """마감 리마인더용 추적 상태. {job_id: {...}}"""
    return _read_json(TRACKED_FILE, dict, "tracked_jobs.json")


def save_tracked(tracked: dict) -> None:
    atomic_write_json(TRACKED_FILE, tracked)


# --------------------------------------------------------------------------
# 날짜
# --------------------------------------------------------------------------

def _parse_date(text: str) -> Optional[datetime]:
    """날짜 표기를 KST 자정 기준 datetime으로 파싱한다.

    하이브레인 목록은 두 자리 연도(`26.10.23`)를, JSON-LD는 네 자리
    연도(`2026-10-07`)를 쓴다. 두 형태를 모두 받는다. 두 자리 연도는
    2000년대로 해석한다.
    """
    m = re.search(r"(\d{4}|\d{2})\D+(\d{1,2})\D+(\d{1,2})", text or "")
    if not m:
        return None
    year = int(m.group(1))
    if year < 100:
        year += 2000
    try:
        return datetime(year, int(m.group(2)), int(m.group(3)), tzinfo=KST)
    except ValueError:
        return None


def _today_kst() -> datetime:
    return datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)


def compute_d_day(end_date: str) -> Optional[int]:
    """마감일까지 남은 일수. 오늘=0(D-DAY), 내일=1. 파싱 실패 시 None."""
    deadline = _parse_date(end_date)
    if not deadline:
        return None
    return (deadline - _today_kst()).days


def d_day_label(job: dict) -> str:
    """공고의 마감 상태를 짧은 배지 문자열로."""
    if job.get("always_open"):
        return "상시"
    d = job.get("d_day")
    if d is None:
        return ""
    if d < 0:
        return "마감"
    if d == 0:
        return "D-DAY"
    return f"D-{d}"


# --------------------------------------------------------------------------
# 목록 수집
# --------------------------------------------------------------------------

def extract_job_id(href: str) -> str:
    match = re.search(r"/recruits/(\d+)", href)
    return match.group(1) if match else ""


def _looks_like_job_list(html: str) -> bool:
    """응답이 실제 채용 목록 페이지인지 최소 검증. (차단 페이지/빈 응답 거르기)"""
    return bool(html) and 'id="articleList"' in html


class FetchError(RuntimeError):
    """목록을 가져오지 못했다. 메시지는 운영자가 바로 이해할 원인 요약이다."""


# 같은 실행 안에서 다시 시도해도 결과가 같은 응답. 재시도는 요청만 낭비한다.
_PERMANENT_HINTS = {
    "ScraperAPI": {
        401: "ScraperAPI 키가 거부됨(401) — 키가 무효이거나 계정이 해지/만료됨. SCRAPER_API_KEY를 갱신하세요.",
        403: "ScraperAPI 크레딧 소진 또는 요금제 제한(403). ScraperAPI 대시보드를 확인하세요.",
    },
    "직접 요청": {
        403: "사이트가 이 실행 환경(GitHub Actions)의 접속을 거부함(403).",
        401: "사이트가 인증을 요구함(401).",
    },
}


def _fetch_via_scraperapi(api_key: str, url: str = LIST_URL) -> str:
    # HTTPS 엔드포인트를 사용해 프록시 구간 신뢰성을 높인다.
    proxied = (
        "https://api.scraperapi.com/"
        f"?api_key={api_key}&url={quote(url)}"
    )
    resp = requests.get(proxied, timeout=SCRAPERAPI_TIMEOUT)
    resp.raise_for_status()
    return resp.text


def _fetch_direct(url: str = LIST_URL) -> str:
    resp = requests.get(url, headers=BROWSER_HEADERS, timeout=DIRECT_TIMEOUT)
    resp.raise_for_status()
    return resp.text


def _hide_key(text: str) -> str:
    """예외 문자열에 섞인 ScraperAPI 키를 가린다. (URL 쿼리에 들어간다)"""
    return re.sub(r"(api_key=)[^&\s]+", r"\1***", text)


def _try_method(name: str, fetch_fn, attempts: int = 0, quiet: bool = False) -> tuple[Optional[str], str]:
    """한 가지 방식(ScraperAPI 또는 직접)을 재시도와 함께 실행한다.

    (HTML, 실패 사유)를 반환한다. 성공하면 사유는 빈 문자열이다.
    401/403처럼 다시 해도 같은 응답은 재시도하지 않는다.
    """
    attempts = attempts or MAX_ATTEMPTS
    reason = ""
    for attempt in range(1, attempts + 1):
        try:
            if not quiet:
                log(f"{name} 시도 {attempt}/{attempts}...")
            html = fetch_fn()
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            hint = _PERMANENT_HINTS.get(name, {}).get(status)
            log(f"  {name} 실패: HTTP {status}")
            if hint:
                log(f"  {hint} (재시도하지 않습니다)")
                return None, hint
            reason = f"{name} HTTP {status}"
        except requests.RequestException as e:
            log(f"  {name} 실패: {type(e).__name__}: {_hide_key(str(e))}")
            reason = f"{name} 네트워크 오류({type(e).__name__})"
        else:
            if _looks_like_job_list(html):
                if not quiet:
                    log(f"  {name} 성공")
                return html, ""
            log(f"  {name} 응답에 채용 목록이 없습니다. (차단/빈 응답 가능성)")
            reason = f"{name} 응답에 채용 목록 없음"

        if attempt < attempts:
            wait = BACKOFF_BASE * attempt
            log(f"  {wait}초 후 재시도...")
            time.sleep(wait)

    log(f"{name} 최종 실패")
    return None, reason


# 이번 실행에서 다시 써도 소용없다고 확인된 방식. (예: ScraperAPI 키가 401로 거부됨)
# 누락 보충처럼 요청이 여러 번 이어질 때 같은 거절을 페이지마다 반복하지 않는다. main()이 비운다.
_DISABLED_METHODS: set[str] = set()


def _fetch_chain(url: str, attempts: int = 0, quiet: bool = False) -> str:
    """URL 하나를 ScraperAPI(키가 있으면) → 직접 요청 순서로 가져온다. 실패하면 FetchError.

    quiet=True면 성공한 요청은 로그를 남기지 않는다. (누락 보충처럼 여러 페이지를 읽을 때)
    """
    reasons = []
    scraper_api_key = os.environ.get("SCRAPER_API_KEY", "").strip()

    if scraper_api_key and "ScraperAPI" not in _DISABLED_METHODS:
        html, reason = _try_method("ScraperAPI", lambda: _fetch_via_scraperapi(scraper_api_key, url), attempts, quiet)
        if html is not None:
            return html
        reasons.append(reason)
        if reason in _PERMANENT_HINTS["ScraperAPI"].values():
            _DISABLED_METHODS.add("ScraperAPI")
            log("ScraperAPI가 거절해 직접 요청으로 폴백합니다. 이번 실행의 나머지 요청도 직접 보냅니다.")
        else:
            log("ScraperAPI가 실패하여 직접 요청으로 폴백합니다.")

    html, reason = _try_method("직접 요청", lambda: _fetch_direct(url), attempts, quiet)
    if html is not None:
        return html
    reasons.append(reason)

    raise FetchError(" / ".join(r for r in reasons if r) or "모든 방식으로 페이지를 가져오지 못했습니다.")


def fetch_page() -> str:
    """신규 채용 목록(최근 3일) HTML을 가져온다. 실패하면 각 방식의 사유를 담은 FetchError."""
    return _fetch_chain(LIST_URL)


def _clean(text: str) -> str:
    """공백/개행을 한 칸으로 정리."""
    return re.sub(r"\s+", " ", text or "").strip()


_DATE_RE = re.compile(r"\d{2,4}\.\d{1,2}\.\d{1,2}")
# 마감이 가까우면 사이트가 마감일 대신 '내일마감' 같은 말을 쓴다. (2026-12 실측: 목록의 약 5%)
_RELATIVE_DEADLINE_WORDS = (("오늘", 0), ("금일", 0), ("내일", 1), ("명일", 1), ("모레", 2))


def _relative_deadline_days(text: str) -> Optional[int]:
    """'내일마감', 'D-3', '3일 남음' 같은 상대 마감 표기를 오늘부터의 일수로. 모르면 None."""
    t = re.sub(r"\s+", "", text or "")
    if re.search(r"D-?DAY", t, re.I):
        return 0
    m = re.search(r"D-(\d{1,3})", t, re.I) or re.search(r"(\d{1,3})일(?:남음|후|전|뒤)", t)
    if m:
        return int(m.group(1))
    for word, days in _RELATIVE_DEADLINE_WORDS:
        if word in t:
            return days
    return None


def parse_receipt(text: str) -> tuple[str, str, str]:
    """목록의 접수 기간 칸을 (시작일, 마감일, 표시용 기간)으로.

    형태(2026-12 실측):
      '26.11.18 ~ 26.12.17'  시작 ~ 마감
      '26.11.18 ~ 내일마감'   마감이 임박하면 마감일 자리에 상대 표기가 온다
      '관련URL참조', '채용시까지', '상시' 등  날짜 없음
    '~'가 있으면 오른쪽만 마감으로 본다. 예전에는 날짜 칸만 세어 '시작일'을 마감일로 읽었고,
    그래서 내일 마감하는 공고가 '이미 마감'으로 분류돼 조용히 버려졌다.
    마감을 해석하지 못하면 마감일을 비워 둔다(마감으로 보지 않는다).
    """
    text = _clean(text)
    if "~" in text:
        left, right = (part.strip() for part in text.split("~", 1))
    else:
        left, right = "", text
    m = _DATE_RE.search(left)
    start_date = m.group(0) if m else ""
    m = _DATE_RE.search(right)
    if m:
        end_date = m.group(0)
    else:
        days = _relative_deadline_days(right) if right else None
        end_date = (_today_kst() + timedelta(days=days)).strftime("%y.%m.%d") if days is not None else ""
    if start_date and end_date:
        period = f"{start_date} ~ {end_date}"
    elif start_date:
        period = f"{start_date} ~ {right}" if right else start_date   # 해석 못 한 마감 표기는 그대로 보여 준다
    else:
        period = end_date
    return start_date, end_date, period


def parse_job_row(li) -> Optional[dict]:
    """채용 목록의 <li.row> 하나를 구조화된 dict로 변환한다.

    목록에는 제목과 접수 기간만 있다. 기관명·직종 등은 상세 페이지의
    JSON-LD에서 따로 보강한다. (enrich_jobs)
    """
    link_tag = li.find("a", href=True)
    if not link_tag:
        return None

    href = unescape(link_tag["href"])
    job_id = extract_job_id(href)
    if not job_id:
        return None

    title = _clean(link_tag.get("title", "")) or _clean(link_tag.get_text(strip=True))
    if not title:
        return None

    # 접수 기간 (시작 ~ 마감)
    receipt_span = li.find("span", class_="td_receipt")
    receipt_text = _clean(receipt_span.get_text(" ", strip=True)) if receipt_span else ""
    start_date, end_date, period = parse_receipt(receipt_text)

    # 상시채용 여부 (접수 기간 텍스트에 '상시' 등이 들어가는 경우)
    always_open = any(k in receipt_text for k in ("상시", "수시", "채용시"))
    if not period and receipt_text:
        # '공고문참조', '채용시까지', '상시' 같은 안내는 사이트 표현 그대로 보여 준다. '채용시까지'는 뽑히면
        # 바로 닫히는 공고라 '상시'로 바꿔 적으면 천천히 지원해도 되는 것처럼 읽힌다.
        period = receipt_text

    # 등록/수정일. 누락 보충 때 어디까지 읽을지 판단하는 데 쓴다.
    registered_el = li.find("span", class_="td_rdtm")
    registered = _clean(registered_el.get_text(strip=True)) if registered_el else ""

    return {
        "id": job_id,
        "title": title,
        "period": period,
        "start_date": start_date,
        "end_date": end_date,
        "always_open": always_open,
        "d_day": compute_d_day(end_date) if end_date else None,
        "registered": registered,
        # 보강 필드 (상세 페이지에서 채워짐)
        "org": "",
        "industry": "",
        "employment_type": "",
        "summary": "",
        "url": f"{BASE_URL}/recruitment/recruits/{job_id}",
    }


def parse_job_list(html: str) -> list[dict]:
    """목록 HTML에서 공고를 파싱한다. 중복 ID는 처음 것만 남긴다."""
    soup = BeautifulSoup(html, "html.parser")
    article_list = soup.find("ul", id="articleList")
    if not article_list:
        log("articleList를 찾을 수 없습니다.")
        return []

    jobs: list[dict] = []
    seen_ids: set[str] = set()
    for li in article_list.find_all("li", class_="row"):
        job = parse_job_row(li)
        if job and job["id"] not in seen_ids:
            seen_ids.add(job["id"])
            jobs.append(job)
    # 새 마감 표기가 생기면 알 수 있게 남긴다. (해석 못 한 공고는 마감으로 치지 않고 그대로 보낸다)
    odd = [j["period"] for j in jobs if "~" in j["period"] and not j["end_date"]]
    if odd:
        log(f"마감 표기를 해석하지 못한 공고 {len(odd)}건 (예: '{odd[0]}') — 마감일 없이 보냅니다.")
    return jobs


def scrape_jobs() -> list[dict]:
    """목록을 가져와 파싱한다. 실패하면 FetchError — 빈 목록으로 숨기지 않는다.

    목록 페이지는 왔는데 공고가 0건이면 사이트 마크업이 바뀌었을 가능성이 크다.
    (최근 3일 신규 목록이 비는 일은 사실상 없다) 이것도 실패로 본다.
    """
    jobs = parse_job_list(fetch_page())
    if not jobs:
        raise FetchError("목록 페이지는 받았지만 공고를 하나도 파싱하지 못했습니다 (사이트 구조 변경 가능성).")
    return jobs


# --------------------------------------------------------------------------
# 누락 보충 — 목록 창(3일)보다 긴 공백 뒤에 진행 중 공고 목록을 더 읽는다
# --------------------------------------------------------------------------

def catchup_url(page: int) -> str:
    # 사이트가 페이지 링크에 쓰는 형식을 그대로 쓴다.
    return (f"{BASE_URL}/recruitment/recruits?page={page}&pagingno=1&listType=ING"
            f"&pagesize=50&sortType=SORTDTM&limit={CATCHUP_PAGE_SIZE}&displayType=TIT&siteid=1")


def needs_catchup(last_success: str) -> bool:
    """마지막 성공일이 신규 목록이 덮는 날짜보다 앞이면 True. 기록이 없으면 판단하지 않는다.

    신규 목록은 72시간이 아니라 날짜로 자른다(2026-12 실측: 오늘·어제·그제). 그래서 시간으로 재면
    월 13:45 성공 → 목 01:00 성공(59시간)처럼 월요일 오후 공고가 빠지는 경우를 놓친다.
    """
    since = _parse_date((last_success or "")[:10])
    return since is not None and (_today_kst() - since).days >= LIST_WINDOW_DAYS


def catchup_start(health: dict) -> str:
    """이번 성공에서 메워야 할 공백의 시작 시각. 없으면 빈 문자열.

    지난번 보충이 차단으로 중간에 끊겼다면(backfill_from) 그 시점부터 다시 메운다.
    """
    candidates = [health.get("backfill_from", "")]
    if needs_catchup(health.get("last_success", "")):
        candidates.append(health["last_success"])
    parsed = []
    for c in candidates:
        try:
            parsed.append((datetime.fromisoformat(c), c))
        except (TypeError, ValueError):
            continue
    return min(parsed)[1] if parsed else ""


def _upper_median(dates: list) -> datetime:
    return sorted(dates)[len(dates) // 2]


def catch_up(gap_from: str, recent_count: int, fetcher=None,
             known_ids: Optional[set] = None, clock=None) -> tuple[list[dict], dict]:
    """공백 시작(gap_from) 무렵까지 진행 중 공고 목록을 거슬러 읽는다.

    목록은 정렬 시각 최신순이고, 각 줄의 날짜(td_rdtm)는 대개 그 정렬 시각과 같다.
    예외가 있다: 유료 노출(PLAT 등)이나 끌어올린 공고는 날짜는 오래됐는데 앞쪽에 섞인다
    (2026-12 실측: 1페이지에 11/27 공고). 그래서 한 줄의 날짜로 판단하지 않고 페이지의
    중앙값으로 판단한다. 예전에는 '페이지에 컷오프보다 오래된 줄이 하나라도 있으면 멈춤'이라
    끌어올린 공고 하나에 걸려 6일 공백을 하나도 메우지 못하고 '완료'로 끝났다(11/29).

    - 시작: 최근 3일치는 신규 목록이 이미 담고 있다. 3일 목록 건수 × CATCHUP_START_RATIO
      지점부터 읽는다. 첫 페이지가 통째로 3일보다 오래됐으면 너무 멀리 온 것이니 페이지 번호를
      반으로 줄여 다시 시작한다. (빈틈 없이 3일 경계 안쪽에서 시작하는 것이 중요하다)
    - 끝: 페이지 중앙값이 (공백 시작일 - 1일)보다 오래되면, 또는 목록이 끝나면 완료.
    - 중단: 차단되거나 시간 제한(CATCHUP_TIME_BUDGET)에 닿으면 그때까지 읽은 것만 쓰고
      retry=True. 다음 성공 때 이어서 메운다.
      상한(CATCHUP_MAX_PAGES)에 닿으면 사실상 목록 전체를 읽은 것이라 다시 시도하지 않는다.

    (공고 목록, 보고용 정보)를 돌려준다.
    """
    fetch = fetcher or (lambda url: _fetch_chain(url, attempts=1, quiet=True))
    real_clock = clock is None
    clock = clock or time.monotonic
    deadline = clock() + max(0, CATCHUP_TIME_BUDGET)
    if real_clock:
        deadline = min(deadline, _RUN_STARTED + RUN_SOFT_DEADLINE)
    known_ids = known_ids or set()
    since = _parse_date(gap_from[:10].replace("-", "."))
    cutoff = (since - timedelta(days=1)) if since else None
    window_start = _today_kst() - timedelta(days=LIST_WINDOW_DAYS)
    info = {"pages": 0, "complete": False, "retry": False, "reason": "", "from": gap_from, "found": 0}

    if cutoff is not None and cutoff >= window_start:
        info.update(complete=True, reason="공백이 3일 목록 안에 있음")
        return [], info

    page = max(1, int(recent_count * CATCHUP_START_RATIO) // CATCHUP_PAGE_SIZE)
    anchored = page == 1          # 3일 경계 안쪽에서 시작했음이 확인됐는가
    collected: list[dict] = []
    have: set[str] = set()

    log(f"{human_time(gap_from)} 이후 공백을 메우려고 진행 중 공고 목록을 읽습니다 "
        f"({page}페이지부터, 최대 {CATCHUP_MAX_PAGES}페이지).")
    while info["pages"] < max(0, CATCHUP_MAX_PAGES):
        if clock() >= deadline:
            info.update(retry=True, reason=f"시간 제한에 닿아 {page}페이지 앞에서 멈춤")
            break
        if info["pages"]:
            time.sleep(CATCHUP_DELAY)
        try:
            rows = parse_job_list(fetch(catchup_url(page)))
        except FetchError as e:
            info.update(retry=True, reason=f"{page}페이지에서 중단: {e}")
            break
        info["pages"] += 1
        fresh = [r for r in rows if r["id"] not in have]
        if not fresh:
            info.update(complete=True, reason="목록 끝")
            break
        dates = [d for d in (_parse_date(r.get("registered", "")) for r in rows) if d]
        if dates:
            log(f"  {page}페이지: {len(rows)}건, {max(dates):%m/%d}~{min(dates):%m/%d} "
                f"(중앙값 {_upper_median(dates):%m/%d})")
        # 시작 페이지가 3일 목록과 이어지는지: 절반 이상이 그 목록에 실제로 있어야 한다. 날짜만 보면
        # 끌어올린 공고 한 줄(최근 날짜) 때문에 너무 깊은 곳을 안쪽으로 오인해 사이를 건너뛴다.
        overlaps = (sum(r["id"] in known_ids for r in rows) * 2 >= len(rows) if known_ids
                    else not dates or max(dates) >= window_start)
        if not anchored and page > 1 and not overlaps:
            page = max(1, page // 2)
            log(f"  시작 지점이 3일 경계를 지나쳐 {page}페이지로 물러납니다.")
            continue
        anchored = True
        collected.extend(fresh)
        have.update(r["id"] for r in fresh)
        if cutoff is None or (dates and _upper_median(dates) < cutoff):
            info.update(complete=True, reason="공백 시작 시점까지 읽음")
            break
        page += 1
    else:
        info["reason"] = f"{CATCHUP_MAX_PAGES}페이지 상한에 닿음"

    info["found"] = sum(1 for r in collected if r["id"] not in known_ids)
    log(f"누락 보충: {info['pages']}페이지 읽음, 3일 목록에 없던 공고 {info['found']}건"
        f" ({info['reason'] or '완료'})")
    return collected, info


def merge_jobs(primary: list[dict], extra: list[dict]) -> list[dict]:
    """ID 기준으로 합친다. 같은 공고는 primary 쪽을 쓴다."""
    have = {j["id"] for j in primary}
    return primary + [j for j in extra if j["id"] not in have and not have.add(j["id"])]


# --------------------------------------------------------------------------
# 상세 보강 (JSON-LD)
# --------------------------------------------------------------------------

def parse_job_detail(html: str) -> dict:
    """상세 페이지에서 기관명·기관유형·직종·요약을 뽑는다.

    CSS 클래스 대신 schema.org JSON-LD(JobPosting)와 og:description을 쓴다.
    이 둘은 SEO용이라 사이트 개편에도 비교적 안정적이다.
    """
    soup = BeautifulSoup(html, "html.parser")
    out = {"org": "", "industry": "", "employment_type": "", "summary": "", "posted": "", "found": False}

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        if isinstance(data, list):
            data = next((d for d in data if isinstance(d, dict)
                         and d.get("@type") == "JobPosting"), None)
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        out["found"] = True

        org = data.get("hiringOrganization")
        if isinstance(org, dict):
            out["org"] = _clean(org.get("name", ""))
        out["industry"] = _clean(data.get("industry", ""))
        out["posted"] = _clean(data.get("datePosted", ""))

        # 사이트가 직종을 모르면 '공고문참조' 같은 자리표시자를 넣는다. 노이즈라 버린다.
        emp = _clean(data.get("employmentType", ""))
        if emp and emp not in ("공고문참조", "공고참조", "기타"):
            out["employment_type"] = emp
        break

    og = soup.find("meta", property="og:description")
    if og and og.get("content"):
        out["summary"] = _clean(og["content"])

    return out


# 상세 요청이 차단/제한되면 fetch_job_detail이 이 값을 돌려준다. 나머지 요청은 보내지 않는다.
BLOCKED = {"_blocked": True}


def _page_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return _clean(unescape(m.group(1)))[:60] if m else ""


def _is_login_page(html: str) -> bool:
    """회원전용 공고의 상세 주소가 돌려주는 로그인 화면인가. (HTTP 200, 제목은 사이트 기본 제목)"""
    return "회원전용" in html and re.search(r"""name=["']passwd["']""", html) is not None


def fetch_job_detail(job_id: str) -> dict:
    """한 공고의 상세 정보를 가져온다. 실패하면 빈 dict, 차단/제한이면 BLOCKED."""
    try:
        resp = requests.get(
            f"{BASE_URL}/recruitment/recruits/{job_id}",
            headers=BROWSER_HEADERS,
            timeout=ENRICH_TIMEOUT,
        )
        if resp.status_code in (401, 403, 429):
            log(f"  상세 보강 차단됨 (id={job_id}): HTTP {resp.status_code}")
            return BLOCKED
        resp.raise_for_status()
        detail = parse_job_detail(resp.text)
        if not detail["found"]:
            if _is_login_page(resp.text):
                return {"_members_only": True}
            # 로그인 화면도 아닌데 공고 정보가 없다: 차단/확인 페이지이거나 삭제된 공고다.
            return {"_no_posting": True, "_title": _page_title(resp.text)}
        return detail
    except Exception as e:   # 상세는 덤이다. 예상 못 한 형식 하나가 전체 알림을 막으면 안 된다.
        log(f"  상세 보강 실패 (id={job_id}): {type(e).__name__}")
        return {}


def enrich_jobs(jobs: list[dict], fetcher=fetch_job_detail) -> int:
    """알림할 공고에 상세 정보를 덧붙인다. 보강 성공 건수를 반환한다.

    베스트 에포트다. 네트워크가 흔들려도 공고 자체는 제목·기간만으로
    정상 발송된다.
    """
    if not ENRICH or not jobs:
        return 0

    targets = jobs[:ENRICH_MAX]
    if len(jobs) > len(targets):
        log(f"상세 보강은 상위 {ENRICH_MAX}건만 수행합니다. (전체 {len(jobs)}건)")

    log(f"상세 정보 보강 중... ({len(targets)}건, 동시 {ENRICH_WORKERS})")

    # 첫 요청으로 차단 여부를 먼저 확인한다. 막혀 있으면 나머지를 보내지 않는다.
    first = fetcher(targets[0]["id"])
    if first is BLOCKED or first.get("_blocked"):
        warn(f"상세 페이지 요청이 차단되어 보강을 건너뜁니다. ({len(targets)}건은 제목·기간만으로 발송)")
        return 0
    # 회원전용 공고는 로그인 화면을 돌려준다. 열려 있는 정상 공고이므로 표시만 하고 그대로 알린다.
    # (2026-12-22 실측: 마감 임박 30건 중 15건. 예전에는 차단이나 '이미 내려간 공고'로 오인했다)
    # 로그인 화면도 공고도 아닌 응답이 ENRICH_EMPTY_LIMIT건 쌓이면 차단으로 보고 멈춘다.
    state = {"odd": 0, "title": "", "stopped": False}
    lock = threading.Lock()

    def note(d):
        if d.get("_blocked"):
            state["stopped"] = True
        elif d.get("_no_posting"):
            state["odd"] += 1
            state["title"] = state["title"] or d.get("_title", "")
            if state["odd"] >= ENRICH_EMPTY_LIMIT:
                state["stopped"] = True

    note(first)

    def fetch_one(job):
        with lock:
            if state["stopped"]:
                return {}
        d = fetcher(job["id"])
        with lock:
            note(d)
        return d

    rest = targets[1:]
    workers = max(1, min(ENRICH_WORKERS, len(rest) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        details = [first] + list(pool.map(fetch_one, rest))
    enriched = members = 0
    for job, detail in zip(targets, details, strict=True):
        if detail.get("_members_only"):
            job["members_only"] = True
            members += 1
        if not detail or any(detail.get(k) for k in ("_blocked", "_no_posting", "_members_only")):
            continue
        for key in ("org", "industry", "employment_type", "summary"):
            if detail.get(key):
                job[key] = detail[key]
        if detail.get("org") or detail.get("industry"):
            enriched += 1
    if members:
        log(f"  회원전용 공고 {members}건 — 상세는 로그인해야 보입니다. 제목·기간으로 알립니다.")
    if state["stopped"]:
        warn(f"상세 보강 도중 차단 또는 공고 정보 없는 응답이 이어져(예: '{state['title']}') 나머지 요청을 멈췄습니다.")
    elif state["odd"]:
        log(f"  공고 정보 없는 상세 페이지 {state['odd']}건 (삭제된 공고일 수 있음, 예: '{state['title']}')")
    log(f"상세 보강 완료: {enriched}/{len(targets)}건")
    return enriched


# --------------------------------------------------------------------------
# 선별·정렬
# --------------------------------------------------------------------------

def matches_filters(job: dict, include: list[str], exclude: list[str]) -> bool:
    """키워드 필터 통과 여부. include가 비면 전부 통과, exclude는 항상 적용."""
    haystack = " ".join(
        str(job.get(k, "")) for k in ("title", "org", "industry", "employment_type")
    ).lower()
    if any(k in haystack for k in exclude):
        return False
    if include and not any(k in haystack for k in include):
        return False
    return True


def is_closed(job: dict) -> bool:
    return not job.get("always_open") and job.get("d_day") is not None and job["d_day"] < 0


def sort_key(job: dict):
    """마감 임박 순 → 그 외는 뒤로. 동률은 ID 내림차순(최신 먼저)으로 안정화."""
    d = job.get("d_day")
    newest = -int(job["id"]) if job.get("id", "").isdigit() else 0
    if job.get("always_open") or d is None or d < 0:
        return (1, 0, newest)
    return (0, d, newest)


# --------------------------------------------------------------------------
# Slack 메시지
# --------------------------------------------------------------------------

def _cut(text: str, limit: int) -> str:
    text = _clean(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def mrk(text: str, limit: int = 200) -> str:
    """사이트에서 온 문자열을 Slack mrkdwn에 안전하게 넣는다.

    &, <, > 는 Slack의 제어 문자라 그대로 두면 링크가 깨지거나 `<!channel>` 같은
    멘션이 된다. 먼저 길이를 자르고(섹션 3000자 제한) 그 다음 이스케이프한다.
    """
    return html_escape(_cut(text, limit), quote=False)


def _link_label(text: str) -> str:
    # 링크 문법 <url|label> 안에서는 | 도 구분자다.
    return mrk(text, 300).replace("|", "｜")


def _code(text: str, limit: int = 80) -> str:
    # 코드 스팬 안에서는 백틱이 스팬을 닫는다.
    return mrk(text, limit).replace("`", "'")


def _registered_label(job: dict) -> str:
    d = _parse_date(job.get("registered", ""))
    return f"{d.month}/{d.day} 등록" if d else ""


def _job_block(job: dict) -> dict:
    """공고 한 건을 Slack 섹션 블록으로. (기존 포맷 유지 + 정보 보강)"""
    lines = [f"> *<{job['url']}|{_link_label(job['title'])}>*"]

    period = _code(job.get("period", ""))
    # 마감일이 없는 공고는 기간 칸의 사이트 표현이 곧 상태다. 배지를 덧붙이지 않는다.
    badge = "" if period and job.get("always_open") else d_day_label(job)
    when = "  ｜  ".join(f"`{x}`" for x in (period, badge) if x)
    # 수집이 막힌 동안 올라와 늦게 찾은 공고는 언제 올라온 것인지 밝힌다.
    late = _registered_label(job) if job.get("late") else ""
    if late:
        when = f"{when}  ｜  _{late}_" if when else f"_{late}_"
    if when:
        lines.append(f"> 📅 {when}")
    if job.get("members_only"):
        lines.append("> 🔒 회원전용 — 로그인해야 상세가 보입니다")

    meta = " · ".join(mrk(x, 100) for x in (job.get("org"), job.get("industry"),
                                           job.get("employment_type")) if x)
    if meta:
        lines.append(f"> 🏢 {meta}")

    return {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        "accessory": {
            "type": "button",
            "text": {"type": "plain_text", "text": "지원하기", "emoji": True},
            "url": job["url"],
            "style": "primary",
        },
    }


def build_slack_message(
    jobs: list[dict],
    *,
    title: str = "",
    total: Optional[int] = None,
    part: int = 1,
    parts: int = 1,
    color: str = "#0054a6",
    kind: str = "new",
    remaining: int = 0,
) -> dict:
    """공고 목록을 Slack 메시지로 만든다.

    total과 part/parts는 이번 실행에서 보내는 몫 기준이다. 다음 실행으로 넘어가는 건수는
    remaining으로 따로 알린다. (예전에는 대기열 전체 기준이라 (5/19) 뒤가 사라진 것처럼 보였고,
    같은 공고가 실행마다 '새로운 263건'으로 다시 세어졌다)
    """
    now = datetime.now(KST)
    timestamp = now.strftime("%Y. %m. %d  %H:%M KST")
    shown = len(jobs)
    total = shown if total is None else total

    header_line = title or "*📢  하이브레인 신규 채용공고*"
    if parts > 1:
        header_line += f"  _({part}/{parts})_"

    what = "마감이 임박한 채용공고" if kind == "reminder" else "새로운 채용공고"
    summary = f"🏢 하이브레인  ｜  🔔 *{total}건*의 {what}"
    if parts > 1:
        summary += f"  ｜  이 메시지 {shown}건"
    if remaining:
        summary += f"  ｜  나머지 {remaining}건은 다음 실행에 이어서 보냅니다"
    late = sum(1 for j in jobs if j.get("late"))
    if late:
        summary += f"  ｜  ⏪ 수집이 막힌 동안 올라와 늦게 찾은 공고 {late}건 포함"

    blocks: list[dict] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header_line}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": summary}]},
        {"type": "divider"},
    ]

    blocks.extend(_job_block(job) for job in jobs)

    blocks.append({"type": "divider"})
    blocks.append({
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "📋 전체 채용공고 보기", "emoji": True},
                "url": f"{BASE_URL}/recruitment/recruits?listType=D3NEW",
            },
        ],
    })
    blocks.append({
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": f"🤖 HiBrain Job Alert  ｜  {timestamp}"}],
    })

    # 첨부만 있으면 푸시 알림·검색에 내용이 안 보인다. fallback은 화면에는 그려지지 않는다.
    plain_title = re.sub(r"[*_~`]", "", title).strip() or "하이브레인 신규 채용공고"
    fallback = f"{plain_title} {shown}건" if parts == 1 else f"{plain_title} {shown}건 ({part}/{parts})"
    return {"attachments": [{"color": color, "fallback": fallback, "blocks": blocks}]}


# --------------------------------------------------------------------------
# Slack 전송
# --------------------------------------------------------------------------

def webhook_label(url: str) -> str:
    """로그에 쓰는 채널 식별자. 저장소가 공개라 실행 로그도 누구나 읽을 수 있으므로
    URL의 어떤 조각(워크스페이스·훅 ID 포함)도 내보내지 않는다. outbox.json의 채널 키와
    앞부분이 같아서, 로그의 채널과 대기열 항목을 맞춰 볼 수 있다."""
    return f"#{channel_key(url)[:8]}"


def redact(text: str, url: str) -> str:
    """응답 메시지에 섞여 있을 수 있는 웹훅 주소를 가린다. 토큰뿐 아니라 워크스페이스·훅 ID
    같은 경로 조각도 지운다(공개 저장소라 실행 로그도 공개다)."""
    text = text.replace(url, "***")
    for part in url.split("://", 1)[-1].split("/")[1:]:
        if len(part) >= 4 and part != "services":   # 공통 경로 단어는 남긴다
            text = text.replace(part, "***")
    return text


# 채널(웹훅)이 쓸 수 없게 된 경우의 안내. 운영자가 시크릿을 고쳐야 한다.
SLACK_ERROR_HINTS = {
    "channel_is_archived": "채널이 아카이브되었습니다. 채널을 복구하거나 SLACK_WEBHOOK_URL에서 이 웹훅을 제거하세요.",
    "channel_not_found": "채널을 찾을 수 없습니다. 공개→비공개 전환 후 앱이 채널에서 빠졌을 수 있습니다. 해당 채널에 앱을 다시 초대하세요.",
    "no_service": "웹훅이 삭제되었습니다. Slack 앱 설정에서 새로 발급받아 SLACK_WEBHOOK_URL을 갱신하세요.",
    "no_active_hooks": "이 웹훅에 연결된 활성 훅이 없습니다. 웹훅이 폐기되었으니 SLACK_WEBHOOK_URL에서 제거하거나 새 웹훅으로 교체하세요.",
    "no_team": "워크스페이스에서 앱이 제거되었습니다. 앱을 다시 설치하세요.",
    "invalid_token": "웹훅 토큰이 유효하지 않습니다. 새로 발급받아 SLACK_WEBHOOK_URL을 갱신하세요.",
    "action_prohibited": "워크스페이스 관리 정책으로 이 웹훅이 차단되었습니다.",
}

# 메시지 내용 쪽 문제. 웹훅은 멀쩡하다 — 웹훅을 지우라고 안내하면 안 된다.
PAYLOAD_ERRORS = {
    "invalid_blocks": "메시지 블록 구조를 Slack이 거부했습니다. 코드 쪽 문제입니다.",
    "invalid_payload": "메시지 본문을 Slack이 거부했습니다. 코드 쪽 문제입니다.",
    "msg_too_long": "메시지가 너무 깁니다. JOBS_PER_MESSAGE를 줄이세요.",
    "invalid_attachments": "첨부 구조를 Slack이 거부했습니다. 코드 쪽 문제입니다.",
    "too_many_attachments": "첨부가 너무 많습니다. 코드 쪽 문제입니다.",
}

# 이 시간보다 오래 기다리라는 Retry-After는 다음 실행으로 미룬다.
SLACK_MAX_WAIT = 60


def classify_slack_response(status: int, body: str) -> str:
    """'ok' | 'rejected'(메시지 문제) | 'dead'(웹훅 문제) | 'transient'(일시적)."""
    body = (body or "").strip()
    if status == 200 and body == "ok":
        return "ok"
    if body in PAYLOAD_ERRORS:
        return "rejected"
    if body in SLACK_ERROR_HINTS or status in (403, 404, 410):
        return "dead"
    return "transient"


def explain_slack_error(status: int, body: str) -> tuple[str, bool]:
    """(안내 문구, 영구적 실패 여부)를 반환한다."""
    body = (body or "").strip()
    if body in PAYLOAD_ERRORS:
        return PAYLOAD_ERRORS[body], True
    if body in SLACK_ERROR_HINTS:
        return SLACK_ERROR_HINTS[body], True
    if status in (404, 410):
        return (
            "웹훅이 비활성화되었습니다. 채널 아카이브·앱 제거 등으로 폐기된 웹훅입니다. "
            "SLACK_WEBHOOK_URL에서 제거하거나 새 웹훅으로 교체하세요.",
            True,
        )
    if status == 403:
        return "권한이 없습니다. 비공개 채널로 전환된 뒤 앱이 채널에서 빠졌는지 확인하세요.", True
    if status == 429:
        return "요청이 제한되었습니다.", False
    if status >= 500:
        return "Slack 측 일시적 오류입니다.", False
    return "알 수 없는 오류입니다.", False


def _retry_after(resp) -> Optional[int]:
    try:
        value = int(str(resp.headers.get("Retry-After", "")).strip())
    except (TypeError, ValueError):
        return None
    return max(0, value)


def post_message(url: str, message: dict, label: str) -> str:
    """웹훅 하나에 메시지 하나를 보낸다. classify_slack_response의 결과를 반환한다.

    - 연결 단계에서 실패하면(아무것도 전달되지 않았음이 확실) 백오프 후 재시도한다.
    - 읽기 시간 초과처럼 Slack이 이미 받았을 수도 있는 오류는 재시도하지 않는다.
      바로 재시도하면 같은 메시지가 두 번 올라간다. 대기열에 남겨 다음 실행에 보낸다.
    - 429/5xx는 Retry-After를 지켜 재시도하고, 너무 길면 다음 실행으로 미룬다.
    """
    for attempt in range(1, SLACK_MAX_ATTEMPTS + 1):
        last = attempt == SLACK_MAX_ATTEMPTS
        try:
            resp = requests.post(url, json=message, timeout=SLACK_TIMEOUT, allow_redirects=False)
        except requests.ConnectionError as e:
            if e.args and isinstance(e.args[0], ProtocolError):
                # 연결된 뒤에 끊겼다. 본문이 갔는지 알 수 없고 Slack이 이미 올렸을 수도 있으니(TLS 협상 중에
                # 끊긴 경우도 구분되지 않는다) 바로 다시 보내지 않는다.
                log(f"Slack {label} 응답 전에 연결이 끊김 — 중복을 피하려고 다음 실행에서 재시도합니다.")
                return "transient"
            # 연결 자체가 안 됐다(거부·DNS·ConnectTimeout). 전달된 것이 없으니 다시 보내도 된다.
            log(f"Slack {label} 연결 실패: {type(e).__name__}")
            if last:
                return "transient"
            time.sleep(BACKOFF_BASE * attempt)
            continue
        except requests.RequestException as e:
            log(f"Slack {label} 전송 결과 불명: {type(e).__name__} — 중복을 피하려고 다음 실행에서 재시도합니다.")
            return "transient"

        kind = classify_slack_response(resp.status_code, resp.text)
        if kind == "ok":
            log(f"Slack {label} 전송 완료!")
            return kind

        body = redact((resp.text or "").strip()[:200], url)
        hint, _ = explain_slack_error(resp.status_code, body)
        detail = f"Slack {label} 전송 실패: HTTP {resp.status_code} {body} — {hint}"
        if kind in ("dead", "rejected"):
            warn(detail)
            return kind

        log(detail)
        if resp.status_code != 429 and resp.status_code < 500:
            return "transient"   # 알 수 없는 4xx — 같은 요청을 반복하지 않는다
        wait = _retry_after(resp)
        wait = BACKOFF_BASE * attempt if wait is None else max(1, wait)
        if last or wait > SLACK_MAX_WAIT:
            return "transient"
        log(f"  {wait}초 후 재시도... ({attempt + 1}/{SLACK_MAX_ATTEMPTS})")
        time.sleep(wait)

    return "transient"


def configured_webhooks() -> list[str]:
    """SLACK_WEBHOOK_URL에 설정된 웹훅 목록. 중복은 한 번만 보낸다."""
    raw = os.environ.get("SLACK_WEBHOOK_URL", "")
    return list(dict.fromkeys(u.strip() for u in raw.split(",") if u.strip()))


def alert_webhooks() -> list[str]:
    """봇 상태 경보를 받을 웹훅. 따로 지정하지 않으면 공고 채널로 보낸다."""
    raw = os.environ.get("SLACK_ALERT_WEBHOOK_URL", "")
    urls = list(dict.fromkeys(u.strip() for u in raw.split(",") if u.strip()))
    return urls or configured_webhooks()


def send_to_slack(message: dict, urls: Optional[list[str]] = None) -> tuple[int, int]:
    """메시지 하나를 모든 웹훅에 보낸다. (성공 채널 수, 대상 채널 수)

    대기열 없이 한 번만 보내면 되는 메시지(테스트 메시지, 상태 경보)용이다.
    """
    urls = configured_webhooks() if urls is None else urls
    delivered = 0
    for i, url in enumerate(urls, 1):
        if post_message(url, message, f"채널 {i} ({webhook_label(url)})") == "ok":
            delivered += 1
    if urls:
        log(f"Slack 전송 결과: {delivered}/{len(urls)} 채널 성공")
    return delivered, len(urls)


def chunk(items: list, size: int) -> list[list]:
    size = max(1, size)
    return [items[i:i + size] for i in range(0, len(items), size)]


def per_message() -> int:
    """한 메시지의 공고 수. Slack 블록 상한(첨부당 50개)에 맞춰 조인다."""
    return max(1, min(JOBS_PER_MESSAGE, MAX_JOBS_PER_MESSAGE))


def run_capacity() -> int:
    """채널 하나에 한 실행에서 보낼 수 있는 최대 공고 수."""
    return max(1, MAX_MESSAGES) * per_message()


# --------------------------------------------------------------------------
# 발송 대기열 (outbox.json)
#
# seen_jobs.json의 의미는 그대로다: "더 찾을 필요가 없는 공고" (어느 채널에든 전달됨,
# 필터로 제외됨, 또는 포기함). 이전 버전 코드도 그대로 읽는다.
# 채널별로 아직 못 보낸 공고는 outbox.json에 쌓아 두고 다음 실행에 이어서 보낸다.
# 한 채널이 잠깐 죽어도 그 채널의 몫이 사라지지 않고, 사이트 수집이 실패한 날에도
# 밀린 알림은 나간다. 공개 저장소이므로 웹훅 주소나 토큰은 저장하지 않는다.
# --------------------------------------------------------------------------

OUTBOX_VERSION = 1
SNAPSHOT_KEYS = ("id", "title", "url", "period", "start_date", "end_date",
                 "always_open", "org", "industry", "employment_type", "registered", "late", "members_only")


def channel_key(url: str) -> str:
    """웹훅을 구분하는 키. 해시의 앞부분만 써서 주소를 확인하는 지문으로도 못 쓰게 한다."""
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def _valid_item(it) -> bool:
    return (
        isinstance(it, dict)
        and it.get("kind") in ("new", "reminder")
        and str(it.get("id", "")).isdigit()
        and isinstance(it.get("job"), dict)
        and bool(it["job"].get("title"))
        and str(it["job"].get("url", "")).startswith(f"{BASE_URL}/")
    )


def load_outbox() -> dict:
    """대기열을 읽는다. 깨져 있으면 재시도분만 잃으므로 빈 대기열로 진행하되 실패로 보고한다."""
    empty = {"version": OUTBOX_VERSION, "channels": {}}
    data = _read_json(OUTBOX_FILE, dict, "outbox.json")
    if not data:
        return empty
    channels = data.get("channels")
    if data.get("version") != OUTBOX_VERSION or not isinstance(channels, dict):
        problem = "outbox.json의 버전/형식을 알 수 없어 빈 대기열로 진행합니다."
        warn(problem)
        STATE_PROBLEMS.append(problem)
        return empty
    out = {"version": OUTBOX_VERSION, "channels": {}}
    for key, ch in channels.items():
        items = ch.get("pending", []) if isinstance(ch, dict) else []
        good = [it for it in items if _valid_item(it)]
        if len(good) != len(items):
            problem = f"outbox.json에서 손상된 항목 {len(items) - len(good)}개를 버렸습니다."
            warn(problem)
            STATE_PROBLEMS.append(problem)
        out["channels"][str(key)] = {"pending": good}
    return out


def save_outbox(outbox: dict) -> None:
    atomic_write_json(OUTBOX_FILE, outbox)


def queued_new_ids(outbox: dict) -> set[str]:
    return {it["id"] for ch in outbox["channels"].values() for it in ch["pending"] if it["kind"] == "new"}


def enqueue(outbox: dict, urls: list[str], jobs: list[dict], kind: str, today: str) -> None:
    """모든 채널의 대기열에 공고를 넣는다. 같은 (종류, ID)는 한 번만."""
    for url in urls:
        ch = outbox["channels"].setdefault(channel_key(url), {"pending": []})
        have = {(it["kind"], it["id"]) for it in ch["pending"]}
        # 기한이 지나 이번에 버려질 항목은 곧 나갈 알림이 아니다. 리마인더를 막으면 둘 다 안 간다.
        coming = {it["id"] for it in ch["pending"] if it["kind"] == "new" and _send_by(it) >= today}
        for job in jobs:
            if (kind, job["id"]) in have:
                continue
            if kind == "reminder" and job["id"] in coming:
                continue   # 이 채널에는 아직 첫 알림도 안 갔다. 곧 나갈 신규 알림이 리마인더를 겸한다.
            ch["pending"].append({
                "kind": kind,
                "id": job["id"],
                "queued": today,
                "job": {k: job.get(k, "") for k in SNAPSHOT_KEYS},
            })
            have.add((kind, job["id"]))


def hydrate(item: dict) -> dict:
    """대기열 항목을 메시지용 공고로. D-day는 보내는 시점에 다시 계산한다."""
    job = dict(item["job"])
    job["id"] = item["id"]
    job["always_open"] = bool(job.get("always_open"))
    job["d_day"] = compute_d_day(job["end_date"]) if job.get("end_date") else None
    return job


def _deadline(item: dict) -> str:
    """공고의 실제 마감일(ISO 날짜). 상시이거나 모르면 빈 문자열."""
    job = item["job"]
    end = None if job.get("always_open") else _parse_date(job.get("end_date", ""))
    return end.date().isoformat() if end else ""


def _send_by(item: dict) -> str:
    """이 항목을 늦어도 언제까지 보내야 하는가: 마감일과 대기열 보관 기한 중 빠른 날(ISO 날짜)."""
    queued = _parse_date(str(item.get("queued", ""))) or _today_kst()
    limit = (queued + timedelta(days=max(0, OUTBOX_TTL_DAYS))).date().isoformat()
    return min(limit, _deadline(item) or limit)


def expire(ch: dict, today: str) -> list[dict]:
    """마감이 지났거나 TTL보다 오래 기다린 항목을 버리고, 급한 순으로 세운 뒤 길이를 제한한다.

    밀린 공고가 수백 건일 때 새로 찾은 '내일 마감' 공고가 맨 뒤에 서면 차례가 오기 전에 마감된다.
    그래서 보내야 하는 날이 빠른 순으로 세운다. 보관 기한도 함께 보므로 마감이 먼 오래된 항목이
    계속 밀려 기한을 넘기지 않는다. 날짜가 같으면 들어온 순서를 지킨다.
    """
    cutoff = (datetime.fromisoformat(today) - timedelta(days=max(0, OUTBOX_TTL_DAYS))).date().isoformat()
    keep, dropped = [], []
    for it in ch["pending"]:
        d = hydrate(it)["d_day"]
        too_old = str(it.get("queued", today)) < cutoff
        (dropped if (d is not None and d < 0) or too_old else keep).append(it)
    # 같은 날이면 리마인더끼리 모으고(묶음이 잘게 나뉘지 않게), 그다음 실제 마감이 빠른 것부터.
    # 실제 마감까지 봐야 한다: 이틀 묵은 대기열은 모두 '내일까지'라, 새로 찾은 내일 마감 공고와 동률이 된다.
    # 리마인더를 날짜와 무관하게 앞세우면 안 된다: 리마인더가 많은 날 기한이 끝나는 공고가 밀려 버려진다.
    keep.sort(key=lambda it: (_send_by(it), it["kind"] != "reminder", _deadline(it) or "9999"))
    # 넘치면 뒤쪽(가장 여유 있는 것)을 버린다.
    limit = max(1, OUTBOX_MAX_PENDING)
    if len(keep) > limit:
        dropped += keep[limit:]
        keep = keep[:limit]
    ch["pending"] = keep
    return dropped


def adopt_replaced_channel(outbox: dict, urls: list[str]) -> None:
    """웹훅 하나를 새로 발급해 바꿔 끼웠다면 밀린 대기열을 새 웹훅으로 옮긴다.

    대기열은 웹훅 주소로 구분되므로, 그냥 두면 안내대로 웹훅을 바꾼 순간 못 보낸 공고가 모두
    버려진다. 하나가 사라지고 하나가 생긴 경우만 교체로 본다. 채널 추가·삭제나 여러 개가 한꺼번에
    바뀐 경우는 짝을 알 수 없으므로 옮기지 않는다.
    """
    channels = outbox["channels"]
    live = {channel_key(u) for u in urls}
    gone, added = [k for k in channels if k not in live], [k for k in live if k not in channels]
    if len(gone) == 1 and len(added) == 1:
        channels[added[0]] = channels.pop(gone[0])
        for it in channels[added[0]]["pending"]:
            it["queued"] = _today_kst().date().isoformat()   # 죽은 웹훅 뒤에서 보낸 날은 보관 기한에서 뺀다
        n = len(channels[added[0]]["pending"])
        if n:
            log(f"웹훅이 교체되어 밀린 {n}건을 새 웹훅(#{added[0][:8]})으로 옮깁니다.")


def plan_messages(pending: list[dict], per: int, budget: int) -> tuple[dict, dict, int]:
    """이번 실행에서 나갈 (종류별 건수, 종류별 메시지 수, 다음 실행으로 넘어갈 건수)."""
    counts, parts, i = dict.fromkeys(MESSAGE_STYLE, 0), dict.fromkeys(MESSAGE_STYLE, 0), 0
    while i < len(pending) and budget > 0:
        kind, n = pending[i]["kind"], 0
        while i < len(pending) and pending[i]["kind"] == kind and n < per:
            i, n = i + 1, n + 1
        counts[kind] += n
        parts[kind] += 1
        budget -= 1
    return counts, parts, len(pending) - i


MESSAGE_STYLE = {
    "new": ("", "#0054a6"),
    "reminder": ("*⏰  마감 임박 채용공고*", "#e8912d"),
}


def drain(outbox: dict, urls: list[str], seen: list[str], today: str) -> dict:
    """채널마다 대기열을 순서대로 보낸다. 묶음 하나가 전달될 때마다 상태를 저장한다.

    - 채널마다 한 실행에 최대 MAX_MESSAGES개 메시지만 보낸다. (밀린 몫이 한꺼번에 쏟아지지 않게)
    - 한 채널이 실패하면 그 채널만 멈추고 다른 채널은 계속 보낸다.
    - Slack이 메시지 내용을 거부하면 한 건씩 다시 보내 문제의 공고만 걸러낸다.
    """
    seen_set = set(seen)
    per = per_message()
    stats = {"delivered": {}, "failed": [], "dead": [], "expired": 0, "rejected": [], "backlog": 0,
             "dead_urls": []}

    def settle(ch, items):
        """항목을 대기열에서 빼고, 신규 공고는 seen에 기록한다. 대기열을 먼저 저장한다."""
        ids = {id(it) for it in items}
        ch["pending"] = [it for it in ch["pending"] if id(it) not in ids]
        for it in items:
            if it["kind"] == "new" and it["id"] not in seen_set:
                seen.append(it["id"])
                seen_set.add(it["id"])
        save_outbox(outbox)
        save_seen(seen)

    for i, url in enumerate(urls, 1):
        label = f"채널 {i} ({webhook_label(url)})"
        ch = outbox["channels"].setdefault(channel_key(url), {"pending": []})
        stats["delivered"][label] = 0

        gone = expire(ch, today)
        if gone:
            stats["expired"] += len(gone)
            warn(f"{label}: 오래되었거나 마감된 미전송 공고 {len(gone)}건을 대기열에서 정리했습니다.")
            settle(ch, gone)

        budget = max(1, MAX_MESSAGES)
        counts, parts, remaining = plan_messages(ch["pending"], per, budget)
        part_no = {k: 0 for k in MESSAGE_STYLE}
        rejected_here = 0

        while ch["pending"] and budget > 0:
            kind = ch["pending"][0]["kind"]
            batch = []
            for it in ch["pending"]:
                if it["kind"] != kind or len(batch) == per:
                    break
                batch.append(it)
            title, color = MESSAGE_STYLE[kind]
            part_no[kind] += 1

            def build(items, title=title, color=color, total=counts[kind],
                      part=part_no[kind], nparts=parts[kind], kind=kind, remaining=remaining):
                return build_slack_message(
                    [hydrate(it) for it in items], title=title, color=color,
                    total=total, part=part, parts=nparts, kind=kind, remaining=remaining,
                )

            result = post_message(url, build(batch), label)
            budget -= 1

            if result == "rejected" and len(batch) > 1 and rejected_here < 3:
                # 어느 공고 때문인지 한 건씩 확인한다. 거부가 계속되면 코드 쪽 문제이니 멈춘다.
                for it in list(batch):
                    one = post_message(url, build([it]), label)
                    if one == "ok":
                        settle(ch, [it])
                        stats["delivered"][label] += 1
                    elif one == "rejected":
                        rejected_here += 1
                        stats["rejected"].append(it["id"])
                        error(f"{label}: 공고 {it['id']}의 메시지를 Slack이 거부해 이 공고는 건너뜁니다.",
                              title="메시지 거부")
                        settle(ch, [it])
                        if rejected_here >= 3:
                            break
                    else:
                        result = one
                        break
                    time.sleep(1)
                else:
                    continue
                if result == "rejected":
                    stats["failed"].append(label)
                    break
            elif result == "rejected":
                rejected_here += 1
                stats["rejected"].append(batch[0]["id"])
                error(f"{label}: 공고 {batch[0]['id']}의 메시지를 Slack이 거부해 이 공고는 건너뜁니다.",
                      title="메시지 거부")
                settle(ch, batch)
                if rejected_here >= 3:
                    stats["failed"].append(label)
                    break
                continue

            if result == "ok":
                settle(ch, batch)
                stats["delivered"][label] += len(batch)
                if ch["pending"] and budget > 0:
                    time.sleep(1)   # Slack 권장: 웹훅당 초당 1건 이하
                continue

            (stats["dead"] if result == "dead" else stats["failed"]).append(label)
            if result == "dead":
                stats["dead_urls"].append(url)
            break

        stats["backlog"] += len(ch["pending"])
        if ch["pending"] and label not in stats["failed"] + stats["dead"]:
            log(f"{label}: {len(ch['pending'])}건은 다음 실행에 이어서 보냅니다. (한 실행당 메시지 {MAX_MESSAGES}개 제한)")

    # 설정에서 빠진 채널의 대기열은 아무도 보낼 수 없다. 지운다.
    live = {channel_key(u) for u in urls}
    for key in [k for k in outbox["channels"] if k not in live]:
        n = len(outbox["channels"][key]["pending"])
        if n:
            log(f"더 이상 설정에 없는 채널의 미전송 {n}건을 정리합니다.")
        del outbox["channels"][key]
    save_outbox(outbox)
    return stats


# --------------------------------------------------------------------------
# 마감 임박 리마인더
# --------------------------------------------------------------------------

def prune_tracked(tracked: dict) -> dict:
    """마감이 지난 공고와 오래된 항목을 추적 상태에서 지운다."""
    alive = {}
    for job_id, info in tracked.items():
        if not isinstance(info, dict):
            continue
        d = compute_d_day(info.get("end_date", ""))
        if d is None or d < 0:
            continue
        alive[job_id] = info
    if len(alive) > TRACK_LIMIT:
        # 마감이 먼 것부터 버린다.
        ordered = sorted(alive.items(), key=lambda kv: compute_d_day(kv[1].get("end_date", "")) or 0)
        alive = dict(ordered[:TRACK_LIMIT])
    return alive


def track_jobs(tracked: dict, jobs: list[dict]) -> dict:
    """알릴 공고를 마감 리마인더 대상으로 등록한다.

    등록 시점에 이미 지나간 기준은 '보냄'으로 미리 표시한다. 그러지 않으면
    D-2 공고가 신규 알림과 마감 임박 알림에 같은 주기에 두 번 등장한다.
    """
    for job in jobs:
        if job.get("always_open") or job.get("d_day") is None or job["d_day"] < 0:
            continue
        already = [day for day in REMINDER_DAYS if job["d_day"] <= day]
        tracked.setdefault(job["id"], {
            "title": job["title"],
            "url": job["url"],
            "end_date": job["end_date"],
            "period": job.get("period", ""),
            "org": job.get("org", ""),
            "industry": job.get("industry", ""),
            "employment_type": job.get("employment_type", ""),
            "members_only": bool(job.get("members_only")),
            "reminded": already,
        })
    return tracked


def due_reminders(tracked: dict) -> list[dict]:
    """오늘 리마인더를 보낼 공고. 보냄 표시를 tracked에 바로 남긴다.

    지나간 기준을 한 번에 모두 소비한다. D-1에 처음 확인된 공고가 D-3·D-1 기준으로
    두 번 알림되는 일이 없다. 전송은 대기열이 책임지므로 되돌리기가 필요 없다.
    """
    due = []
    for job_id, info in tracked.items():
        d = compute_d_day(info.get("end_date", ""))
        if d is None or d < 0:
            continue
        reminded = set(info.get("reminded") or [])
        passed = {day for day in REMINDER_DAYS if d <= day}
        if not passed or passed <= reminded:
            continue
        info["reminded"] = sorted(reminded | passed, reverse=True)
        due.append({
            "id": job_id,
            "title": info.get("title", ""),
            "url": info.get("url", ""),
            "period": info.get("period", ""),
            "start_date": "",
            "end_date": info.get("end_date", ""),
            "org": info.get("org", ""),
            "industry": info.get("industry", ""),
            "employment_type": info.get("employment_type", ""),
            "always_open": False,
            "members_only": bool(info.get("members_only")),
            "d_day": d,
        })
    due.sort(key=sort_key)
    return [j for j in due if j["title"] and j["url"]]


# --------------------------------------------------------------------------
# 상태 감시 — 수집이 계속 실패하는데 아무도 모르는 일이 없게 한다
# --------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="minutes")


def load_health() -> dict:
    data = _read_json(HEALTH_FILE, dict, "health.json")
    recent = data.get("recent") or ""
    health = {
        "consecutive_failures": int(data.get("consecutive_failures") or 0),
        "failing_since": data.get("failing_since") or "",
        "last_error": data.get("last_error") or "",
        "last_alert": data.get("last_alert") or "",
        "alerted": bool(data.get("alerted")),
        "last_success": data.get("last_success") or "",
        # 누락 보충이 차단으로 끊긴 공백의 시작. 다음 수집 성공 때 여기서부터 다시 메운다.
        "backfill_from": data.get("backfill_from") or "",
        # 죽은 웹훅을 마지막으로 알린 시각. 모든 채널이 살아 있으면 비운다.
        "dead_alert": data.get("dead_alert") or "",
        # 최근 수집 결과. 'o' 성공, 'x' 실패, 오래된 것부터.
        "recent": "".join(c for c in str(recent) if c in "ox")[-HEALTH_HISTORY:],
    }
    # 보내지 못한 복구 알림의 내용. 보낼 때까지만 남아 있다.
    health.update({k: data[k] for k in ("recovered_from", "recovered_note") if data.get(k)})
    return health


def save_health(health: dict) -> None:
    atomic_write_json(HEALTH_FILE, health)


def _hours_since(iso: str) -> float:
    try:
        then = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return float("inf")
    return (datetime.now(KST) - then).total_seconds() / 3600


_WEEKDAYS = "월화수목금토일"


def human_time(iso: str) -> str:
    """'2026-11-30T03:38+09:00' → '11/30(월) 03:38'. 사람이 읽는 알림·로그용. 못 읽으면 그대로."""
    try:
        t = datetime.fromisoformat(iso).astimezone(KST)
    except (TypeError, ValueError):
        return iso
    return f"{t.month}/{t.day}({_WEEKDAYS[t.weekday()]}) {t:%H:%M}"


def outage_hours(health: dict) -> float:
    """수집이 성공하지 못한 시간. 성공 기록이 없으면 첫 실패부터 센다."""
    since = health.get("last_success") or health.get("failing_since")
    if not since or int(health.get("consecutive_failures") or 0) == 0:
        return 0.0
    hours = _hours_since(since)
    return 0.0 if hours == float("inf") else max(0.0, hours)


def success_rate(health: dict) -> str:
    recent = health.get("recent", "")
    return f"최근 {len(recent)}회 중 {recent.count('o')}회 성공" if recent else "기록 없음"


def health_update(health: dict, ok: bool, reason: str = "") -> tuple[Optional[str], bool]:
    """수집 결과를 기록한다. (보낼 경보 종류, 장애로 볼지)를 돌려준다.

    경보 종류:
      'failing'   — 마지막 성공 후 HEALTH_ALERT_HOURS가 지났다 (이후 HEALTH_REALERT_HOURS마다 한 번)
      'recovered' — 경보를 보낸 뒤 처음 성공
      None        — 보낼 것 없음
    장애로 볼지: 마지막 성공 후 HEALTH_ALERT_HOURS가 지났으면 True (실행을 실패로 표시).
    그 전의 실패는 이 사이트에서 흔한 일시적 차단이므로 경고만 남긴다.
    """
    now = _now_iso()
    health["recent"] = (health.get("recent", "") + ("o" if ok else "x"))[-HEALTH_HISTORY:]
    if ok:
        action = "recovered" if health.get("alerted") else None
        health.update(consecutive_failures=0, failing_since="", last_error="",
                      alerted=False, last_success=now)
        return action, False

    health["consecutive_failures"] = int(health.get("consecutive_failures") or 0) + 1
    if not health.get("failing_since"):
        health["failing_since"] = now
    health["last_error"] = reason[:300]
    if outage_hours(health) < max(1, HEALTH_ALERT_HOURS):
        return None, False
    if health.get("alerted") and _hours_since(health.get("last_alert", "")) < HEALTH_REALERT_HOURS:
        return None, True
    health["alerted"] = True
    health["last_alert"] = now
    return "failing", True


def _run_url() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo, run_id = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID")
    return f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""


def build_health_message(action: str, health: dict) -> dict:
    run_url = _run_url()
    if action == "recovered":
        text = (f"✅ *하이브레인 알림 봇이 복구되었습니다.*\n"
                f"공고 수집이 다시 정상입니다. (이전 마지막 성공: {human_time(health.get('recovered_from', '')) or '기록 없음'})")
        if health.get("recovered_note"):
            text += f"\n{health['recovered_note']}"
        color = "#2eb67d"
    else:
        last_ok = human_time(health.get("last_success", "")) or "기록 없음"
        hours = int(outage_hours(health))
        text = (f"🚨 *하이브레인 공고 수집이 {hours}시간째 성공하지 못했습니다.*\n"
                f"그동안 새 공고를 확인하지 못합니다. 수집이 되살아나면 그사이 올라온 진행 중 공고를 모아서 보냅니다.\n"
                f"• 그사이 올라왔다가 마감되는 공고는 보내지 못합니다. 급하면 "
                f"<{BASE_URL}/recruitment/recruits?listType=D3NEW|사이트에서 최근 공고를 직접 확인>해 주세요.\n"
                f"• 원인: {mrk(health.get('last_error', ''), 300)}\n"
                f"• 마지막 성공: {last_ok}  ｜  연속 실패 {health['consecutive_failures']}회  ｜  {success_rate(health)}")
        color = "#e01e5a"
    if run_url:
        text += f"\n• 실행 로그: <{run_url}|GitHub Actions>"
    return {"attachments": [{
        "color": color,
        "fallback": re.sub(r"[*_]", "", text.split("\n")[0]),
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
    }]}


def report_dead_channels(health: dict, labels: list[str], dead_urls: list[str]) -> None:
    """죽은 공고 채널을 아직 살아 있는 웹훅(경보 채널, 없으면 다른 공고 채널)으로 알린다.

    죽은 채널에는 알릴 방법이 없다. 경보 채널을 따로 두라고 안내하는 이유가 이것이다.
    HEALTH_REALERT_HOURS마다 한 번만 알리고, 채널이 모두 살아나면 기록을 지운다.
    """
    if not dead_urls:
        if health.get("dead_alert"):
            health["dead_alert"] = ""
            save_health(health)
        return
    targets = [u for u in dict.fromkeys(alert_webhooks() + configured_webhooks()) if u not in dead_urls]
    if not targets or _hours_since(health.get("dead_alert", "")) < HEALTH_REALERT_HOURS:
        return
    text = (f"🚨 *공고 채널로 알림을 보낼 수 없습니다.*\n• {', '.join(labels)}: 웹훅이 삭제됐거나 채널이 보관되었습니다.\n"
            f"• Slack 앱에서 웹훅을 새로 만들어 `SLACK_WEBHOOK_URL` 시크릿을 바꿔 주세요. "
            f"못 보낸 공고는 {OUTBOX_TTL_DAYS}일까지 보관했다가 새 웹훅으로 보냅니다.")
    if len(dead_urls) > 1:
        # 한꺼번에 바꾸면 어느 대기열이 어느 웹훅 것인지 알 수 없어 옮기지 못한다.
        text += "\n• 여러 개라면 *하나씩* 바꾸고, 사이에 예약 실행이 한 번 지나가게 해 주세요. 한꺼번에 바꾸면 밀린 공고를 옮기지 못합니다."
    run_url = _run_url()
    if run_url:
        text += f"\n• 실행 로그: <{run_url}|GitHub Actions>"
    # 경보 채널이 따로 있으면 거기만, 없으면 살아 있는 첫 공고 채널에만 보낸다.
    message = {"attachments": [{"color": "#e01e5a", "fallback": "🚨 공고 채널로 알림을 보낼 수 없습니다.",
                                "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}]}
    if any(send_to_slack(message, [u])[0] for u in targets[:1]):
        health["dead_alert"] = _now_iso()
        save_health(health)


def send_health_alert(action: str, health: dict) -> bool:
    urls = alert_webhooks()
    if not urls:
        return False
    delivered, _ = send_to_slack(build_health_message(action, health), urls)
    return delivered > 0


# --------------------------------------------------------------------------
# 실행 결과 보고
# --------------------------------------------------------------------------

def write_report(summary: dict, report_path: str = "") -> None:
    """실행 요약을 JSON 파일과 Actions 요약 화면(GITHUB_STEP_SUMMARY)에 남긴다."""
    if report_path:
        try:
            Path(report_path).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            warn(f"실행 요약 파일을 쓰지 못했습니다: {e}")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        rows = [
            ("결과", "✅ 정상" if summary.get("ok") else "❌ 실패"),
            ("모드", summary.get("mode", "")),
            ("수집", f"{summary.get('collected', 0)}건" if summary.get("fetch_ok") else f"실패 — {summary.get('fetch_error', '')}"),
            ("신규", f"{summary.get('new', 0)}건 (대기열 등록 {summary.get('queued', 0)}건)"),
            ("필터 제외", f"{summary.get('filtered', 0)}건"),
            ("누락 보충", (f"{summary['catchup_pages']}페이지, 3일 목록 밖 {summary.get('catchup_found', 0)}건 "
                          f"중 새로 보낼 공고 {summary.get('late_queued', 0)}건"
                         + ("" if summary.get("catchup_complete") else " (일부만)"))
                        if "catchup_pages" in summary else "-"),
            ("리마인더", f"{summary.get('reminders', 0)}건"),
            ("채널별 전달", ", ".join(f"{k}: {v}건" for k, v in summary.get("delivered", {}).items()) or "-"),
            ("미전송 대기", f"{summary.get('backlog', 0)}건"),
            ("연속 수집 실패", f"{summary.get('consecutive_failures', 0)}회"
                            + (f" (마지막 성공 후 {summary['outage_hours']:.0f}시간)" if summary.get("outage_hours") else "")),
            ("최근 수집", summary.get("success_rate", "-")),
        ]
        if summary.get("problems"):
            rows.append(("문제", "<br>".join(html_escape(p) for p in summary["problems"])))
        table = "| 항목 | 값 |\n| --- | --- |\n" + "\n".join(f"| {k} | {v} |" for k, v in rows)
        try:
            with open(step_summary, "a", encoding="utf-8") as f:
                f.write(f"### HiBrain Job Alert\n\n{table}\n")
        except OSError:
            pass


def set_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{name}={value}\n")
        except OSError:
            pass


# --------------------------------------------------------------------------
# 실행
# --------------------------------------------------------------------------

MODES = ("live", "dry-run", "test-message")


def run_dry(jobs: list[dict], seen: list[str], outbox: dict, summary: dict) -> None:
    """보내지 않고, 상태도 바꾸지 않고, 무엇을 보낼지만 보여준다. (상세 요청도 하지 않는다)"""
    waiting = queued_new_ids(outbox)
    known = set(seen) | waiting
    found = sorted((j for j in jobs if j["id"] not in known), key=sort_key)
    include, exclude = _env_list("JOB_INCLUDE_KEYWORDS"), _env_list("JOB_EXCLUDE_KEYWORDS")
    new = [j for j in found if matches_filters(j, include, exclude) and not is_closed(j)]
    summary.update(new=len(found), filtered=len(found) - len(new), queued=min(len(new), run_capacity()),
                   deferred=max(0, len(new) - run_capacity()))
    if len(new) < len(found):
        log(f"[드라이런] 키워드·마감으로 {len(found) - len(new)}건 제외 (상세를 읽지 않으므로 키워드는 제목으로만 검사)")
    if waiting:
        log(f"[드라이런] 이미 대기열에 있는 {len(waiting)}건은 미리보기에 넣지 않습니다. 실제 실행에서는 함께 나갑니다.")
    log(f"[드라이런] 신규 {len(new)}건 — 이번 실행이라면 채널당 최대 {run_capacity()}건을 보냅니다.")
    for i, batch in enumerate(chunk(new[:run_capacity()], per_message()), 1):
        msg = build_slack_message(batch, total=min(len(new), run_capacity()), part=i,
                                  parts=math.ceil(min(len(new), run_capacity()) / per_message()))
        blocks = msg["attachments"][0]["blocks"]
        log(f"[드라이런] 메시지 {i}: 공고 {len(batch)}건, 블록 {len(blocks)}개")
        if i == 1:
            print(json.dumps(msg, ensure_ascii=False, indent=2))


def run_test_message(jobs: list[dict], urls: list[str], summary: dict) -> bool:
    """샘플 공고로 실제 메시지를 한 번 보낸다. 상태는 바꾸지 않는다.

    목록을 못 가져왔으면(jobs가 비면) 만들어 둔 예시로 보낸다. 웹훅을 새로 만들었을 때 확인하는 수단인데,
    사이트가 막는 날이 더 많아 목록에 기대면 정작 필요할 때 쓸 수 없다.
    """
    sample = sorted(jobs, key=sort_key)[:per_message()]
    if sample:
        enrich_jobs(sample)
    else:
        today = _today_kst()
        end = (today + timedelta(days=7)).strftime("%y.%m.%d")
        sample = [{"id": "0", "title": "예시 공고 (실제 공고가 아닙니다)", "end_date": end, "d_day": 7,
                   "period": f"{today:%y.%m.%d} ~ {end}", "url": f"{BASE_URL}/recruitment/recruits?listType=D3NEW"}]
    log(f"[테스트 메시지] 공고 {len(sample)}건을 샘플로 Slack에 전송합니다.")
    msg = build_slack_message(sample, title=f"🧪 [테스트] 하이브레인 신규 채용 {len(sample)}건")
    delivered, total = send_to_slack(msg, urls)
    summary["delivered"] = {"테스트": delivered}
    return delivered == total


def run_live(jobs: list[dict], fetch_ok: bool, urls: list[str], seen: list[str],
             outbox: dict, summary: dict, on_queued=None) -> dict:
    """새 공고를 대기열에 저장하고 보낸다. 전송 결과(stats)를 돌려준다.

    on_queued는 대기열이 디스크에 저장된 직후, 전송 전에 불린다.
    """
    today = _today_kst().date().isoformat()
    refresh_seen(seen, jobs)

    # 1) 신규 공고 선별: seen에도 없고 대기열에도 없는 것.
    #    전부 대기열에 넣는다. 한 번에 몇 건을 보낼지는 대기열(drain)이 조절한다.
    #    예전처럼 '다음 수집 때 다시 찾기'로 미루면, 수집이 자주 막히는 지금은 며칠씩
    #    묶이다가 3일 목록 창을 벗어나 사라진다. 대기열은 수집 실패와 무관하게 매번 빠진다.
    known = set(seen) | queued_new_ids(outbox)
    claimed = sorted((j for j in jobs if j["id"] not in known), key=sort_key)
    if fetch_ok:
        log(f"신규 공고: {len(claimed)}개")
    else:
        log("수집에 실패해 새 공고 확인은 건너뛰고, 대기열에 남은 것만 보냅니다.")
    if len(claimed) > run_capacity():
        log(f"채널당 이번 실행에 {run_capacity()}건까지 보내고, 나머지는 다음 실행에 이어서 보냅니다.")
    summary.update(new=len(claimed), deferred=max(0, len(claimed) - run_capacity()))

    # 2) 보강(최대 ENRICH_MAX건, 마감 임박 순)·필터.
    enrich_jobs(claimed)
    include, exclude = _env_list("JOB_INCLUDE_KEYWORDS"), _env_list("JOB_EXCLUDE_KEYWORDS")
    kept = [j for j in claimed if matches_filters(j, include, exclude)]
    if include or exclude:
        log(f"키워드 필터 적용: {len(kept)}/{len(claimed)}건 통과")
    # 이미 마감된 공고는 알리지 않는다. (목록에는 며칠 더 남아 있는 경우가 있다)
    closed = [j for j in kept if is_closed(j)]
    if closed:
        log(f"이미 마감된 공고 {len(closed)}건은 알리지 않습니다.")
    kept = [j for j in kept if j not in closed]
    kept_ids = {j["id"] for j in kept}
    filtered = [j for j in claimed if j["id"] not in kept_ids]
    summary.update(queued=len(kept), filtered=len(filtered),
                   late_queued=sum(1 for j in kept if j.get("late")))

    # 3) 리마인더: 사이트 요청이 필요 없으니 수집이 실패한 날에도 계산한다.
    tracked = load_tracked() if (REMINDER_DAYS or TRACKED_FILE.exists()) else {}
    due: list[dict] = []
    if REMINDER_DAYS:
        tracked = track_jobs(prune_tracked(tracked), kept)
        due = due_reminders(tracked)
        if due:
            log(f"마감 임박 리마인더 {len(due)}건 (기준 D-{REMINDER_DAYS})")
    summary["reminders"] = len(due)

    # 4) 첫 전송 전에 저장: 대기열 → seen(필터 제외분) → 리마인더 상태.
    #    여기서 죽어도 아무것도 잃지 않는다. 다음 실행이 대기열을 이어서 보낸다.
    enqueue(outbox, urls, kept, "new", today)
    enqueue(outbox, urls, due, "reminder", today)
    save_outbox(outbox)
    if filtered:
        seen.extend(j["id"] for j in filtered if j["id"] not in set(seen))
        save_seen(seen)
    if REMINDER_DAYS or TRACKED_FILE.exists():
        save_tracked(prune_tracked(tracked))
    if on_queued:
        on_queued()

    # 5) 채널별로 보낸다. 묶음마다 저장한다.
    stats = drain(outbox, urls, seen, today)
    summary.update(delivered=stats["delivered"], backlog=stats["backlog"], expired=stats["expired"])
    total_delivered = sum(stats["delivered"].values())
    log(f"전송 완료: {total_delivered}건, 미전송 대기 {stats['backlog']}건")

    for label in stats["dead"]:
        summary["problems"].append(f"{label}: 웹훅을 더 이상 쓸 수 없습니다. SLACK_WEBHOOK_URL을 고쳐 주세요.")
    for label in stats["failed"]:
        summary["problems"].append(f"{label}: 전송 실패 — 미전송분은 다음 실행에 다시 보냅니다.")
    if stats["rejected"]:
        summary["problems"].append(f"Slack이 메시지를 거부해 건너뛴 공고: {', '.join(stats['rejected'])}")
    return stats


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="하이브레인 신규 채용공고 Slack 알림")
    parser.add_argument("--mode", choices=MODES,
                        default=os.environ.get("RUN_MODE", "").strip() or "live",
                        help="live: 실제 알림(기본) / dry-run: 보내지 않고 미리보기 / test-message: 샘플 1회 전송")
    parser.add_argument("--report", default="", help="실행 요약 JSON을 쓸 경로")
    args = parser.parse_args(argv)
    mode = args.mode
    if mode not in MODES:
        error(f"알 수 없는 모드: {mode}")
        return 2

    if os.environ.get("TEST_MODE", "").strip().lower() == "true" and mode == "live":
        mode = "test-message"   # 이전 워크플로 입력과의 호환

    STATE_PROBLEMS.clear()
    _DISABLED_METHODS.clear()
    global _RUN_STARTED
    _RUN_STARTED = time.monotonic()
    summary = {"mode": mode, "ok": False, "fetch_ok": False, "collected": 0, "new": 0,
               "queued": 0, "deferred": 0, "filtered": 0, "reminders": 0,
               "delivered": {}, "backlog": 0, "problems": [], "consecutive_failures": 0}

    def finish(code: int) -> int:
        summary["problems"] = summary["problems"] + [p for p in STATE_PROBLEMS if p not in summary["problems"]]
        if STATE_PROBLEMS and code == 0:
            code = 1
        summary["ok"] = code == 0
        for p in summary["problems"]:
            error(p, title="HiBrain 알림")
        write_report(summary, args.report)
        # 여기까지 왔다면 실패는 스크립트가 직접 보고했다. 워크플로의 비상 알림은 필요 없다.
        set_output("failure_reported", "true")
        log("완료" if code == 0 else "실패로 종료합니다 (위의 오류 참고).")
        return code

    urls = configured_webhooks()
    log(f"hibrain.net 채용정보 알림 시작 (모드: {mode}, 채널 {len(urls)}개)")

    # 웹훅이 없으면 알림이 나갈 수 없다. 사이트에 요청하기 전에 멈춘다.
    if mode != "dry-run" and not urls:
        summary["problems"].append("SLACK_WEBHOOK_URL이 비어 있어 알림을 보낼 수 없습니다. "
                                   "미리보기만 하려면 --mode dry-run을 쓰세요.")
        return finish(1)

    if mode == "test-message":
        try:
            jobs = scrape_jobs()
        except FetchError as e:
            jobs = []
            summary.update(fetch_error=str(e))
            warn(f"공고 수집 실패: {e} — 예시 공고로 Slack 연결만 확인합니다.")
        else:
            summary.update(fetch_ok=True, collected=len(jobs))
        return finish(0 if run_test_message(jobs, urls, summary) else 1)

    try:
        seen = load_seen()
    except StateError as e:
        summary["problems"].append(f"{e} 대량 재알림을 막기 위해 실행을 멈춥니다. "
                                   "이전 커밋의 seen_jobs.json으로 복구하세요.")
        return finish(1)
    outbox = load_outbox()

    log("hibrain.net 채용정보 스크래핑 시작...")
    try:
        jobs = scrape_jobs()
        fetch_ok, fetch_error = True, ""
        log(f"총 {len(jobs)}개 공고 발견")
    except FetchError as e:
        jobs, fetch_ok, fetch_error = [], False, str(e)
        log(f"공고를 가져오지 못했습니다: {e}")
    summary.update(fetch_ok=fetch_ok, collected=len(jobs), fetch_error=fetch_error)

    if mode == "dry-run":
        if fetch_ok:
            run_dry(jobs, seen, outbox, summary)
        else:
            summary["problems"].append(f"공고 수집 실패: {fetch_error}")
        return finish(0 if fetch_ok else 1)

    # ---- live ----
    adopt_replaced_channel(outbox, urls)
    health = load_health()
    failing_since = health.get("last_success") or health.get("failing_since", "")

    # 목록 창(3일)보다 긴 공백 뒤라면 그 사이 공고를 더 찾아본다.
    gap_from = catchup_start(health) if fetch_ok else ""
    if gap_from:
        extra, info = catch_up(gap_from, len(jobs), known_ids={j["id"] for j in jobs})
        for j in extra:
            j["late"] = True        # 3일 목록에도 있는 공고는 merge_jobs가 3일 목록 쪽을 쓴다
        before = len(jobs)
        jobs = merge_jobs(jobs, extra)
        summary.update(collected=len(jobs), catchup_pages=info["pages"],
                       catchup_found=len(jobs) - before, catchup_complete=info["complete"])
        # 차단으로 끊겼으면 공백 시작을 기억해 두고 다음 성공 때 이어서 메운다.
        health["backfill_from"] = gap_from if info["retry"] else ""
        if info["retry"]:
            warn(f"누락 보충이 중간에 끊겼습니다 ({info['reason']}). 다음 수집 성공 때 {human_time(gap_from)}부터 이어서 메웁니다.")
        elif not info["complete"]:
            warn(f"누락 보충이 {info['reason']} — 그보다 오래된 공고는 건너뜁니다.")
    action, outage = health_update(health, fetch_ok, fetch_error)
    summary.update(consecutive_failures=health["consecutive_failures"],
                   outage_hours=round(outage_hours(health), 1),
                   last_success=health.get("last_success", ""),
                   success_rate=success_rate(health))
    if not fetch_ok:
        save_health(health)
    # 성공은 찾은 공고가 대기열에 저장된 뒤에 기록한다(on_queued). 먼저 기록하면 그 사이에 죽었을 때
    # 다음 실행이 '공백 없음'으로 보고 누락 보충을 건너뛰어 그 공고를 영영 잃는다.

    if not fetch_ok:
        detail = (f"공고 수집 실패 (연속 {health['consecutive_failures']}회, "
                  f"마지막 성공 후 {outage_hours(health):.0f}시간): {fetch_error}")
        if outage:
            summary["problems"].append(detail)
        else:
            # 일시적 차단은 흔하다. 실행을 빨갛게 만들지 않고 기록만 남긴다.
            warn(f"{detail} — {HEALTH_ALERT_HOURS}시간 동안 성공하지 못하면 경보를 보냅니다.")

    # 수집이 실패해도 밀린 대기열과 리마인더는 보낸다.
    stats = run_live(jobs, fetch_ok, urls, seen, outbox, summary,
                     on_queued=(lambda: save_health(health)) if fetch_ok else None)
    report_dead_channels(health, stats["dead"], stats["dead_urls"])

    if action:
        if action == "recovered":
            health.setdefault("recovered_from", failing_since)   # 재시도라면 처음 기록한 시각을 쓴다
            if summary.get("late_queued"):
                health["recovered_note"] = (f"수집이 막힌 동안 올라온 진행 중 공고 {summary['late_queued']}건을 "
                                            f"더 찾아 차례로 보냅니다.")
        if send_health_alert(action, health):
            log("상태 경보를 Slack에 보냈습니다." if action == "failing" else "복구 알림을 Slack에 보냈습니다.")
        elif action == "failing":
            # 경보가 안 나갔으면 다음 실행에서 다시 시도한다.
            health["alerted"] = False
            save_health(health)
            summary["problems"].append("수집 실패 경보를 Slack에 보내지 못했습니다.")
        else:
            # 복구 알림이 안 나갔다. 경보 상태로 되돌려 다음 성공 때 다시 보낸다.
            health["alerted"] = True
            save_health(health)
            return finish(1 if summary["problems"] else 0)
        if health.pop("recovered_from", None) or health.pop("recovered_note", None):
            health.pop("recovered_note", None)
            save_health(health)

    return finish(1 if summary["problems"] else 0)


if __name__ == "__main__":
    sys.exit(main())
