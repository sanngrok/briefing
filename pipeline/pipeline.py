"""
pipeline.py — 일일 파이프라인 (GitHub Actions cron 에서 실행)

흐름:
  1) 시세 수집 (pykrx)            -> prices upsert
  2) 뉴스 수집 (네이버 검색 API)  -> url_hash 로 dedup, 새 기사만
  3) LLM 감정/태그 (Haiku)        -> news upsert
  4) 감정 일집계                  -> sentiment_daily upsert
  5) 감정 급변 시그널(규칙)       -> signals upsert
  6) LLM 리포트(그라운딩, Sonnet) -> reports upsert
  7) 아침 브리핑 메일             -> Gmail 로 요약 전송 (설정 시)

환경변수 (GitHub repo secrets 로 주입):
  SUPABASE_URL, SUPABASE_KEY        (service_role 키)
  GEMINI_API_KEY                    (Google AI Studio, 무료 티어)
  NAVER_CLIENT_ID, NAVER_CLIENT_SECRET
  GMAIL_ADDRESS, GMAIL_APP_PASSWORD, HOLDING_SYMBOLS  (선택, 아침 브리핑 메일)

로컬에서 알림만 확인:  python pipeline.py --notify-only

의존성: supabase, google-genai, pykrx, requests  (requirements.txt 참고)

주의: pykrx / 네이버 API 응답 필드는 버전·정책에 따라 바뀔 수 있으니
      처음엔 종목 1~2개로 실제 응답을 print 해서 확인 후 매핑하세요.
"""

import os
import re
import sys
import json
import html
import time
import hashlib
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

# third-party(requests/supabase/anthropic/pykrx) 는 각 사용처에서 지연 import 한다.
# 덕분에 시세만 검증(pykrx만 필요)하는 등 일부 단계만 독립 실행할 수 있다.

# ---- 튜닝 파라미터 -----------------------------------------------------
BASELINE_DAYS = 5        # 감정 기준선 계산에 쓸 직전 일수
MIN_NEWS      = 3        # 시그널 발화 최소 기사 수
# 감정 기준표(SENTIMENT_SCALE) 도입으로 점수 눈금이 좁아져서 함께 낮췄다.
# 같은 기사 154건을 두 프롬프트로 채점해 재 보니 표준편차가 0.459 -> 0.305,
# 압축비 0.665 였다. 옛 값(0.40/0.50/0.70)에 그 비율을 곱하면 0.27/0.33/0.47 이고,
# 재계산한 실제 |delta| 분포(0.66 0.53 0.49 0.46 0.33 0.29 ...)에 맞춰 다듬었다.
THRESHOLD     = 0.25     # |오늘 감정 - 기준선| 이 값 이상이면 급변
SEVERITY_HIGH = 0.50     # |delta| 가 이 값 이상이면 high
SEVERITY_MID  = 0.35     # 이 값 이상이면 mid
NEWS_PER_TICKER = 10     # 종목당 수집할 뉴스 개수
PRICE_LOOKBACK_DAYS = 10 # 주말/공휴일 대비: 최근 영업일을 찾기 위한 조회 범위
CHEAP_MODEL   = "gemini-3.5-flash-lite"   # 감정/태그용 (무료 티어)
REPORT_MODEL  = "gemini-3.5-flash"        # 리포트용 (무료 티어)
# 리포트 폴백. 2026-10-14 07:00 ~ 10-15 16:00 KST(약 33시간) 동안 REPORT_MODEL 이
# 503 'high demand' 만 뱉어 리포트가 이틀 통째로 없었다. 같은 키·같은 실행 안에서
# flash-lite 는 그 내내 멀쩡했다(10-15 하루 184건 처리, 429·503 0건) — 장애는
# 계정이 아니라 모델 하나에 묶여 있었다.
#
# 무료 티어 일일 한도는 모델별로 센다(429 본문의 quotaDimensions 에 모델명이 박혀
# 있다). 그래서 모델을 바꾸면 쓰지 않은 버킷이 하나 더 생긴다 — REPORT_MODEL 은
# 20회/일인데, 그 20회를 503 재시도로 다 태운 뒤에도 폴백은 남아 있다.
#
# 품질은 본래 모델보다 떨어질 수 있다. is_valid_report 는 '# 로 시작 + 80자'만
# 보므로 부실한 본문도 통과한다. 그래도 리포트가 아예 없는 것보다는 낫다는 판단이고,
# 이 경로는 본래 모델이 다 실패한 날에만 탄다.
REPORT_FALLBACK_MODEL = "gemini-3.5-flash-lite"
# 시도 순서. 앞에서부터 쓰고, 하나가 리포트를 못 내면 다음으로 넘어간다.
REPORT_MODELS = (REPORT_MODEL, REPORT_FALLBACK_MODEL)
SENTIMENT_CALL_INTERVAL = 4.5  # 초. 무료 티어 분당 15회 제한 대응(호출 간 최소 간격)
# 최근 다섯 번 중 두 번이 리포트 단계의 503 만으로 죽었다. 4회/70초로는 무료 티어의
# 지속형 과부하를 못 넘긴다(2026-09-28 실행이 10·20·40초를 다 쓰고도 실패).
# 5회/225초로 늘렸다 — 감정분석과 달리 하루 한 번뿐이라 길게 기다려도 된다.
REPORT_ATTEMPTS = 5     # 리포트 생성 총 시도 횟수(형태 불량·일시적 오류 공통)
SENTIMENT_ATTEMPTS = 2      # 감정 분석 총 시도 횟수. 기사 수만큼 도는 경로라 짧게 잡는다
SENTIMENT_RETRY_SECONDS = 5 # 감정 분석 재시도 대기
REPORT_RETRY_SECONDS = 15   # 지수 백오프(15 -> 30 -> 60 -> 120초, 합 225초)

# Gemini 호출 타임아웃(밀리초). google-genai 2.25 의 HttpOptions.timeout 은
# 기본값이 None = 무제한이라, 응답이 오지 않으면 영원히 매달린다. 2026-09-21 과
# 09-28 실행이 각각 러너 한도 6시간을 다 태우고 cancelled 로 끝난 원인이다.
#
# 매달림은 예외를 올리지 않기 때문에 아래 재시도 경로에도 걸리지 않는다 —
# 재시도를 아무리 늘려도 손이 닿지 않는다. 시간을 잘라 예외로 바꿔야 비로소
# 재시도가 시작된다.
#
# 값은 단계별로 다르게 잡는다. 감정분석은 기사 수만큼 도는 경로라(45건 × 2회)
# 길게 잡으면 최악의 경우 워크플로 한도(timeout-minutes: 45)를 넘겨 버린다.
# 감정분석은 짧은 JSON 이라 정상이면 수 초다. 20초면 넉넉하고, 전부 매달리는
# 최악의 경우에도 45건 × 2회 × 20초 = 30분으로 워크플로 한도 안에 남는다.
SENTIMENT_TIMEOUT_MS = 20_000
# 리포트는 본문이 길어 느리고, 하루 한 번뿐이라 넉넉히 준다.
REPORT_TIMEOUT_MS = 120_000

# 날짜 기준은 한국 장이다. 예전에는 `date.today()` 로 러너 로컬(=UTC) 날짜를
# 썼는데, 실행이 15:00 UTC 를 넘겨 밀리면 한국 날짜와 하루 어긋난다. 관측된
# 최대 지연이 12.2시간이라 아직 터지지는 않았지만, 아침 실행으로 옮기면서
# 기준을 명시한다.
KST = ZoneInfo("Asia/Seoul")
TODAY = datetime.now(KST).date()

# 브리핑 기준 시각(KST). 이 시각을 경계로 하루치 구간을 자른다.
#
# 아침에 보는 리포트는 "오늘 장"을 다룰 수 없다 — 아직 열리지 않았다. 그래서
# 오늘 날짜로 찍되 내용은 '직전 세션 마감 + 밤사이 뉴스'인 프리마켓 브리핑이다.
#
# 경계를 실제 실행 시각이 아니라 이 고정 시각으로 잡는 이유가 있다. GitHub cron 은
# 중앙값 5시간 18분 밀리는데(최대 12.2시간), 실행 시각을 경계로 쓰면 리포트가
# 다루는 구간이 그날 러너 사정에 따라 들쭉날쭉해진다. 고정해 두면 언제 돌든 같은
# 구간을 다루고, 구간끼리 겹치거나 비지도 않는다.
BRIEFING_CUTOFF_HOUR = 7

# 외부 클라이언트는 지연(lazy) 생성한다.
# 이렇게 하면 시세만 검증할 때(키 불필요)처럼 일부 단계만 import/실행할 수 있다.
_sb = None
_ai = None

def get_sb():
    """Supabase 클라이언트(쓰기: service_role). 최초 호출 시 생성."""
    global _sb
    if _sb is None:
        from supabase import create_client
        _sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    return _sb

def get_ai():
    """Gemini 클라이언트. 최초 호출 시 생성."""
    global _ai
    if _ai is None:
        from google import genai
        _ai = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _ai


def _finish_reason(resp):
    """응답의 finish_reason 이름. 없으면 None. (잘림 판정·진단용)"""
    if not resp.candidates:
        return None
    fr = getattr(resp.candidates[0], "finish_reason", None)
    if fr is None:
        return None
    return getattr(fr, "name", None) or str(fr)


# 잠시 뒤 다시 하면 될 법한 HTTP 상태. 429=레이트리밋, 503=모델 과부하.
TRANSIENT_STATUS = {429, 500, 503, 504}


def _is_timeout(err) -> bool:
    """호출이 시간 안에 안 끝나서 잘린 것인지.

    google-genai 는 내부적으로 httpx 를 쓰고, 타임아웃이면 httpx 예외가 그대로
    올라온다(응답 자체가 없어 APIError 로 감싸이지 않는다). httpx 를 직접
    의존성으로 선언하지 않았으므로 import 대신 예외 사슬의 타입 이름으로 본다.
    """
    seen = set()
    e = err
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if "Timeout" in type(e).__name__:
            return True
        e = e.__cause__ or e.__context__
    return False


def _is_transient(err) -> bool:
    """재시도할 가치가 있는 일시적 오류인지.

    2026-09-22 실행이 `503 UNAVAILABLE: This model is currently experiencing high
    demand` 로 죽어 그날 리포트가 통째로 없었다. 시세·뉴스·감정·시그널은 이미
    적재된 뒤였는데 마지막 한 번의 호출 때문에 잡이 실패했다.

    google-genai 의 APIError 는 HTTP 상태를 `code` 로 들고 있다. 우리가 직접 올린
    RuntimeError(잘림·빈 응답)에는 code 가 없으므로 자연히 제외된다 — 그건 다시
    불러도 같은 이유로 실패할 종류의 오류가 아니라, 응답 내용의 문제다.

    타임아웃도 여기 포함한다. 타임아웃 예외에는 code 가 없어서 넣어 주지 않으면
    "잘라 놓고 재시도는 안 하는" 상태가 된다 — 매달림이 즉시 실패로 바뀔 뿐이다.
    """
    return getattr(err, "code", None) in TRANSIENT_STATUS or _is_timeout(err)


def _thinking_rejected(err) -> bool:
    """모델이 thinking_config 자체를 거부했는지(flash-lite 는 budget=0 을 400 으로 거부).

    메시지에 'thinking'/'budget' 이 들어오리라 기대했지만, 실측해 보니 flash-lite 는
    근거를 밝히지 않는다 — 2026-10-18 에 직접 호출해 받은 본문은 통째로
    `400 INVALID_ARGUMENT. Request contains an invalid argument.` 뿐이었다.
    단어로만 판정하면 여기서 False 가 나와 설정 없이 다시 시도하는 길이 막히고,
    400 은 비일시적이라 리포트가 그대로 죽는다.

    그래서 400 자체를 신호로 본다. 이 경로는 호출부가 disable_thinking=True 로
    불렀을 때만 열리므로, 오판해도 설정 없는 호출 한 번을 더 쓸 뿐이다. 그 호출이
    진짜 잘못된 요청이었다면 거기서 다시 400 이 나 그대로 올라간다.
    """
    if getattr(err, "code", None) == 400:
        return True
    msg = str(err).lower()
    return "thinking" in msg or "budget" in msg


def _generate_text(model: str, prompt: str, max_tokens: int,
                   disable_thinking: bool = False,
                   timeout_ms: int = REPORT_TIMEOUT_MS) -> str:
    """Gemini generate_content 호출 후 텍스트만 반환. (호출부 공통 헬퍼)

    Gemini 3.x 는 내부 '생각(thinking)' 토큰도 max_output_tokens 를 함께 소진한다.
    한도에 걸리면 생각 도중 끊긴 텍스트가 `thought` 표시도 없이 본문으로 내려오기
    때문에(실제로 2026-09-21 리포트가 모델의 자기검증 메모로 저장됐다) 출력 한도를
    넉넉히 잡는 것만으로는 막히지 않는다. 그래서 두 가지를 둔다.

    - 본문 품질이 중요한 호출은 `disable_thinking=True` 로 생각 자체를 끈다.
      thinking_config 지원은 모델마다 갈리므로(flash-lite 는 budget=0 을 400 으로
      거부) 거부되면 설정 없이 한 번 더 시도한다.
    - finish_reason 이 MAX_TOKENS 면 잘린 응답이므로 예외로 올린다. 잘린 텍스트를
      호출부가 정상 응답으로 오인해 저장하는 일을 막는다.

    `timeout_ms` 는 호출마다 건다(클라이언트 전역이 아니라). 감정분석은 기사 수만큼
    도는 경로라 리포트보다 짧게 잡아야 하기 때문이다.
    """
    from google.genai import types

    def _call(thinking_off: bool):
        return get_ai().models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                max_output_tokens=max_tokens,
                thinking_config=(types.ThinkingConfig(thinking_budget=0)
                                 if thinking_off else None),
                http_options=types.HttpOptions(timeout=timeout_ms),
            ),
        )

    try:
        resp = _call(disable_thinking)
    except Exception as e:
        if not disable_thinking or not _thinking_rejected(e):
            raise
        print(f"[llm] {model} 이 thinking_config 를 거부함, 설정 없이 재시도: {e}")
        resp = _call(False)

    reason = _finish_reason(resp)
    text = resp.text
    if not text or not text.strip():
        raise RuntimeError(f"빈 응답 (finish_reason={reason}, model={model})")
    if reason == "MAX_TOKENS":
        raise RuntimeError(
            f"출력이 max_output_tokens={max_tokens} 에서 잘림 (model={model})")
    return text


# ======================================================================
# 1) 시세 수집
# ======================================================================
def fetch_latest_price(symbol: str):
    """pykrx 로 최근 영업일 일봉 1건을 반환. (DB 접근 없음 — 단독 검증 가능)

    주말·공휴일에는 당일 데이터가 없으므로 최근 PRICE_LOOKBACK_DAYS 일을
    조회해 마지막(가장 최근) 영업일 행을 사용한다. 날짜는 TODAY 가 아니라
    실제 체결일(DataFrame 인덱스)을 쓴다.
    반환: {"date","close","change_pct","volume"} 또는 None(데이터 없음).
    """
    from pykrx import stock
    frm = (TODAY - timedelta(days=PRICE_LOOKBACK_DAYS)).strftime("%Y%m%d")
    to  = TODAY.strftime("%Y%m%d")
    df = stock.get_market_ohlcv(frm, to, symbol)
    if df is None or df.empty:
        return None
    r = df.iloc[-1]
    trade_date = df.index[-1].date()   # 실제 체결일 (당일이 아닐 수 있음)
    return {
        "date":       trade_date.isoformat(),
        "close":      float(r["종가"]),
        "change_pct": float(r.get("등락률", 0.0)),
        "volume":     int(r["거래량"]),
    }


def collect_prices(tickers):
    """각 종목의 최근 영업일 일봉을 prices 에 upsert."""
    rows = []
    for t in tickers:
        try:
            price = fetch_latest_price(t["symbol"])
            if price is None:
                print(f"[price] {t['symbol']} 데이터 없음(휴장/미상장) 스킵")
                continue
            rows.append({"ticker_id": t["id"], **price})
        except Exception as e:
            print(f"[price] {t['symbol']} 실패: {e}")
    if rows:
        get_sb().table("prices").upsert(rows, on_conflict="ticker_id,date").execute()
    print(f"[price] {len(rows)}건 upsert")


# ======================================================================
# 2) 뉴스 수집 (네이버 검색 API)
# ======================================================================
def _hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()

def _strip_tags(s: str) -> str:
    """HTML 태그 제거 + 엔티티 복원 (&amp; &quot; &#39; 등). 네이버 응답 정규화."""
    s = re.sub(r"<[^>]+>", "", s or "")
    return html.unescape(s).strip()

def _parse_pubdate(s):
    try:
        return datetime.strptime(s, "%a, %d %b %Y %H:%M:%S %z").isoformat()
    except Exception:
        return None

def parse_news_item(ticker_id, item: dict):
    """네이버 뉴스 API item 1건을 news 행 형태로 변환. (순수 함수 — 네트워크/DB 없음)

    - url 은 originallink(원문) 우선, 없으면 link.
    - url 이 없으면 None 반환(스킵).
    - _desc 는 감정분석 입력용 임시 필드로, DB 저장 전 제거된다.
    """
    url = item.get("originallink") or item.get("link")
    if not url:
        return None
    return {
        "ticker_id":    ticker_id,
        "url_hash":     _hash(url),
        "title":        _strip_tags(item.get("title", "")),
        "url":          url,
        "source":       "naver",
        "published_at": _parse_pubdate(item.get("pubDate")),
        "_desc":        _strip_tags(item.get("description", "")),
    }

def collect_news(tickers):
    """종목 aliases 로 뉴스 검색, url_hash 로 dedup 후 새 기사만 반환."""
    import requests
    headers = {
        "X-NCP-APIGW-API-KEY-ID": os.environ["NAVER_CLIENT_ID"],
        "X-NCP-APIGW-API-KEY":    os.environ["NAVER_CLIENT_SECRET"],
    }
    new_items = []
    seen = set()   # 이번 실행 안에서의 중복(같은 기사 다중 매칭) 방지
    for t in tickers:
        query = (t["aliases"] or [t["name"]])[0]
        try:
            resp = requests.get(
                "https://naverapihub.apigw.ntruss.com/search/v1/news",
                headers=headers,
                # sort=date(최신순)는 검색어가 스치듯 언급된 무관한 기사까지 끌어온다
                # (예: "삼성생명" → 후원 배드민턴 기사). 종목 감정 분석에는
                # 관련도순(sim)이 훨씬 정확해서 sim 을 쓴다.
                params={"query": query, "display": NEWS_PER_TICKER, "sort": "sim"},
                timeout=10,
            )
            items = resp.json().get("items", [])
        except Exception as e:
            print(f"[news] {query} 실패: {e}")
            continue

        for it in items:
            row = parse_news_item(t["id"], it)
            if row is None:
                continue
            h = row["url_hash"]
            if h in seen:
                continue
            # DB 에 이미 있으면 skip (비용 방어: LLM 재호출 금지)
            exists = get_sb().table("news").select("id").eq("url_hash", h).execute()
            if exists.data:
                continue
            seen.add(h)
            new_items.append(row)
    print(f"[news] 신규 {len(new_items)}건")
    return new_items


# ======================================================================
# 3) LLM 감정/태그 (구조화 JSON)
# ======================================================================
# 감정 점수 기준표. 모델이 0.8/0.5 몇 개 값에만 몰리던 문제 때문에 넣었다.
# 실측(1000건)에서 0.8 이 23.3%, 0.5 가 23.2% 를 차지했고, 대시보드는 |점수| 상위
# 기사만 보여주기 때문에 "호재는 늘 +0.8, 악재는 늘 -0.8" 로 보였다.
# 사건 유형을 눈금에 묶어 주면 모델이 중간값을 쓸 근거가 생긴다.
SENTIMENT_SCALE = """\
점수 기준 — 그 회사 주가에 미칠 영향의 크기로 매긴다. 0.05 단위까지 쓸 수 있다.
 +0.9~1.0   피인수·경영권 매각, 대규모 수주, 신약 승인, 실적 서프라이즈 등 회사 가치를 크게 바꾸는 사건
 +0.6~0.8   호실적 발표, 목표주가 상향, 대형 계약 체결, 신제품 흥행
 +0.3~0.5   업황 개선 전망, 중소 규모 계약, 긍정적 애널리스트 언급
 +0.05~0.25 가벼운 긍정 언급, 부수적 호재, 업계 동향 속 긍정적 거론
  0.0       중립. 단순 사실 전달, 회사와 직접 관련 없는 기사, 판단 근거 부족
 -0.05~-0.25 가벼운 부정 언급, 부수적 악재
 -0.3~-0.5   업황 둔화 전망, 소송 제기, 경쟁 심화, 점유율 하락
 -0.6~-0.8   실적 부진, 목표주가 하향, 리콜, 대규모 인력 감축, 주요 계약 해지
 -0.9~-1.0   회계 부정, 상장폐지 위험, 거래정지, 핵심 경영진 구속, 대규모 손실 확정"""


def build_sentiment_prompt(title: str, desc: str) -> str:
    """기사 한 건의 감정 분석 프롬프트. (순수 함수)

    기준표를 함께 주는 이유는 §8-H 참고 — 기준 없이 물으면 모델이 몇 개 값으로
    몰려서, 점수가 사실상 '긍정/부정' 이진값이 된다.
    """
    return (
        "다음 뉴스의 제목과 요약을 보고 JSON 만 출력하라. 다른 말 금지.\n"
        '형식: {"sentiment": -1.0~1.0, "tags": ["..."], "summary": "한 줄 한국어 요약"}\n'
        f"{SENTIMENT_SCALE}\n"
        "사안의 크기에 맞춰 눈금을 세분화하라. 몇 개 값으로 몰지 마라.\n"
        f"제목: {title}\n요약: {desc}"
    )


def parse_sentiment(text: str) -> dict:
    """LLM 응답 텍스트에서 감정 JSON을 파싱·정규화. (순수 함수)

    - ```json 코드펜스/여백을 벗겨 JSON 만 추출.
    - sentiment 는 float 로 강제 후 [-1.0, 1.0] 클램프.
    - tags 는 list[str], summary 는 str 로 정규화.
    - 파싱 불가 시 예외를 던진다(호출부에서 중립 처리).
    """
    data = json.loads(_only_json(text))
    sentiment = max(-1.0, min(1.0, float(data.get("sentiment", 0.0))))
    tags = data.get("tags", [])
    tags = [str(x) for x in tags] if isinstance(tags, list) else []
    summary = str(data.get("summary", "") or "")
    return {"sentiment": sentiment, "tags": tags, "summary": summary}

def enrich_news(items):
    """각 기사에 sentiment(-1~1), tags, 요약을 붙여 news upsert."""
    enriched = []
    for idx, it in enumerate(items):
        if idx > 0:
            time.sleep(SENTIMENT_CALL_INTERVAL)
        prompt = build_sentiment_prompt(it["title"], it["_desc"])
        # 503(모델 과부하)은 이 경로에도 실제로 들어온다. 실패를 중립 0.0 으로
        # 떨어뜨리면 그날 평균이 0 쪽으로 끌려가고, 그게 기준선과 시그널까지
        # 오염시킨다. 그래서 일시적 오류만 한 번 더 시도한다 — 기사 수만큼 도는
        # 경로라 횟수는 짧게 잡았다(SDK 자체 재시도도 이미 있다).
        data = None
        for attempt in range(1, SENTIMENT_ATTEMPTS + 1):
            try:
                # thinking 토큰이 한도를 나눠 쓰므로 짧은 JSON 이어도 여유를 둔다
                text = _generate_text(CHEAP_MODEL, prompt, max_tokens=1000,
                                      timeout_ms=SENTIMENT_TIMEOUT_MS)
                data = parse_sentiment(text)
                break
            except Exception as e:
                if _is_transient(e) and attempt < SENTIMENT_ATTEMPTS:
                    print(f"[sentiment] 일시적 오류({getattr(e, 'code', '?')}), "
                          f"{SENTIMENT_RETRY_SECONDS}초 뒤 재시도")
                    time.sleep(SENTIMENT_RETRY_SECONDS)
                    continue
                print(f"[sentiment] 실패, 중립 처리: {e}")
                break
        if data is None:
            data = {"sentiment": 0.0, "tags": [], "summary": it["title"]}

        enriched.append({
            "ticker_id":    it["ticker_id"],
            "url_hash":     it["url_hash"],
            "title":        it["title"],
            "url":          it["url"],
            "source":       it["source"],
            "published_at": it["published_at"],
            "sentiment":    float(data.get("sentiment", 0.0)),
            "issue_tags":   data.get("tags", []),
            "summary":      data.get("summary", ""),
        })
    if enriched:
        get_sb().table("news").upsert(enriched, on_conflict="url_hash").execute()
    print(f"[sentiment] {len(enriched)}건 처리")

def _only_json(text: str) -> str:
    text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    return text.strip()


# ======================================================================
# 4) 감정 일집계 + 5) 감정 급변 시그널
#    판정 규칙(§7)은 아래 순수 함수로 분리해 단위 테스트로 고정한다.
# ======================================================================
def compute_baseline(history_avgs, today_avg):
    """기준선 = 직전 N일 평균 감정. 히스토리가 없으면 today_avg 로 둔다.

    초기 며칠은 히스토리가 없어 baseline==today_avg → delta 0 → 미발화(정상, §7).
    """
    return sum(history_avgs) / len(history_avgs) if history_avgs else today_avg


def classify_severity(abs_delta):
    """|delta| → 심각도. 경계는 SEVERITY_HIGH / SEVERITY_MID."""
    if abs_delta >= SEVERITY_HIGH:
        return "high"
    if abs_delta >= SEVERITY_MID:
        return "mid"
    return "low"


def decide_signal(avg, baseline, news_count, *, min_news=MIN_NEWS, threshold=THRESHOLD):
    """§7 규칙으로 감정 급변 시그널을 판정. (순수 함수)

    발화 조건: news_count ≥ min_news  AND  |avg - baseline| ≥ threshold.
    반환: 발화 시 {"type","severity","delta"}, 아니면 None.
    """
    delta = avg - baseline
    if news_count < min_news or abs(delta) < threshold:
        return None
    stype = "sentiment_surge_pos" if delta > 0 else "sentiment_surge_neg"
    return {"type": stype, "severity": classify_severity(abs(delta)), "delta": delta}


def previous_briefing_day(d: date) -> date:
    """직전 브리핑이 돌았을 날. 주말은 건너뛴다(cron 이 월~금이므로).

    월요일 아침 브리핑의 직전 브리핑은 금요일 아침이다. 그래서 월요일 구간은
    금요일 07:00 ~ 월요일 07:00 의 72시간이 되고, 금요일 장과 주말 뉴스를 함께
    담는다. 금요일 장은 금요일 아침 브리핑(목요일 장을 다룬다)에는 들어가지
    않았으므로 중복이 아니다.
    """
    prev = d - timedelta(days=1)
    while prev.weekday() >= 5:      # 5=토, 6=일
        prev -= timedelta(days=1)
    return prev


def briefing_window(today: date = None, cutoff_hour: int = None):
    """이 브리핑이 다루는 뉴스 구간 [start, end). KST 기준 aware datetime. (순수 함수)

    직전 브리핑 시점부터 오늘 브리핑 시점까지다. 구간이 서로 겹치지 않으므로
    같은 기사가 두 날의 집계에 들어가지 않는다 — 겹치면 오늘 평균과 기준선이
    같은 기사를 공유해 delta 가 눌린다.
    """
    today = today or TODAY
    cutoff_hour = BRIEFING_CUTOFF_HOUR if cutoff_hour is None else cutoff_hour
    end = datetime.combine(today, dtime(cutoff_hour), tzinfo=KST)
    start = datetime.combine(previous_briefing_day(today), dtime(cutoff_hour), tzinfo=KST)
    return start, end


def aggregate_and_signal(tickers):
    # 이 브리핑이 다루는 구간. 아침 실행이라 '오늘 0시부터'로는 잡히는 기사가
    # 거의 없다 — 직전 세션과 밤사이를 함께 봐야 한다.
    win_start, win_end = briefing_window()
    print(f"[aggregate] 구간 {win_start.isoformat()} ~ {win_end.isoformat()}")
    for t in tickers:
        # 이 구간의 뉴스 감정 모으기
        today_news = get_sb().table("news").select("id,sentiment") \
            .eq("ticker_id", t["id"]) \
            .gte("published_at", win_start.isoformat()) \
            .lt("published_at", win_end.isoformat()) \
            .execute().data
        sents = [n["sentiment"] for n in (today_news or []) if n["sentiment"] is not None]
        if not sents:
            continue
        avg = sum(sents) / len(sents)

        # 기준선 = 직전 BASELINE_DAYS 일 평균 (오늘 제외)
        since = (TODAY - timedelta(days=BASELINE_DAYS)).isoformat()
        hist = get_sb().table("sentiment_daily").select("avg_sentiment") \
            .eq("ticker_id", t["id"]) \
            .gte("date", since).lt("date", TODAY.isoformat()) \
            .execute().data
        baseline = compute_baseline([h["avg_sentiment"] for h in (hist or [])], avg)

        get_sb().table("sentiment_daily").upsert({
            "ticker_id": t["id"], "date": TODAY.isoformat(),
            "avg_sentiment": avg, "news_count": len(sents), "baseline": baseline,
        }, on_conflict="ticker_id,date").execute()

        # 시그널 판정 (순수 함수)
        decision = decide_signal(avg, baseline, len(sents))
        if decision:
            get_sb().table("signals").upsert({
                "ticker_id": t["id"], "date": TODAY.isoformat(),
                "type": decision["type"], "severity": decision["severity"],
                "evidence": {"delta": round(decision["delta"], 3), "avg": round(avg, 3),
                             "baseline": round(baseline, 3), "news_count": len(sents),
                             "news_ids": [n["id"] for n in today_news]},
            }, on_conflict="ticker_id,date,type").execute()
            print(f"[signal] {t['symbol']} {decision['type']} delta={decision['delta']:.2f}")


# ======================================================================
# 6) LLM 리포트 (그라운딩)
# ======================================================================
# 하드룰 §2: 리포트에 투자 자문이 아님을 명시. LLM 출력에 의존하지 않고
# 결정론적으로 부착한다.
REPORT_DISCLAIMER = (
    "> ⚠️ 본 리포트는 공개 데이터 기반의 정보 제공 목적이며, 투자 판단의 근거가 아닙니다."
)

# 프롬프트가 요구하는 리포트 제목. is_valid_report 가 이 형태를 확인한다.
REPORT_HEADING = "## 오늘의 뉴스 감정 브리핑"
MIN_REPORT_CHARS = 80   # 이보다 짧으면 본문이라 볼 수 없다


def strip_markdown_fence(text: str) -> str:
    """본문 전체를 ``` 코드펜스로 감싼 응답이면 펜스를 벗긴다. (순수 함수)

    리포트는 마크다운 자체가 본문이다. 펜스가 남으면 대시보드에서 코드블록으로
    렌더링되고, 제목으로 시작하지도 않아 is_valid_report 에서 헛되게 걸린다.
    """
    body = (text or "").strip()
    if not body.startswith("```"):
        return body
    lines = body.splitlines()[1:]              # ```markdown 등 여는 줄 제거
    if lines and lines[-1].strip() == "```":   # 닫는 줄 제거
        lines = lines[:-1]
    return "\n".join(lines).strip()


def is_valid_report(text) -> bool:
    """리포트로 저장해도 되는 출력인지. (순수 함수)

    모델이 리포트 대신 자기검증 메모를 내려보낸 적이 있어서, 저장 전에 '리포트의
    형태인지'를 결정론적으로 확인한다. 프롬프트가 지시한 대로 마크다운 제목으로
    시작하고 본문이라 할 만한 길이가 있어야 통과다. 메모나 생각 과정은 제목 없이
    시작하므로 여기서 걸러진다.
    """
    if not text:
        return False
    body = text.strip()
    return body.startswith("#") and len(body) >= MIN_REPORT_CHARS


def round_numbers(value, ndigits: int = 3):
    """payload 안의 실수를 반올림. (순수 함수)

    집계값이 0.5750000000000001 이나 -2.7755575615628914e-17 같은 부동소수 꼬리를
    달고 있어서, 모델이 그걸 그대로 리포트 본문에 옮겨 적었다. 근거로 쓰는 숫자라
    정밀도를 크게 줄이지는 않고(시그널 임계치가 소수 둘째 자리), 읽는 데 방해가
    되는 꼬리만 자른다. -0.0 은 0.0 으로 눕힌다.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        rounded = round(value, ndigits)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, dict):
        return {k: round_numbers(v, ndigits) for k, v in value.items()}
    if isinstance(value, list):
        return [round_numbers(v, ndigits) for v in value]
    return value


def build_report_payload(signals_rows, daily_rows, name_of, report_date, covers=None):
    """리포트 LLM 에 넘길 근거 payload. 조회된 실제 행만으로 구성한다(그라운딩). (순수 함수)

    - signals: evidence(jsonb) 를 펼쳐 delta/avg/baseline/news_count 등을 노출.
    - sentiment: 종목별 일집계.
    - covers: 이 리포트가 다루는 뉴스 구간(표시용). 아침 브리핑은 오늘 날짜로
      찍히지만 내용은 직전 세션이라, 본문이 "오늘 장"을 말하지 않도록 구간을
      근거에 실어 준다.
    - 데이터에 없는 값은 만들지 않는다.
    """
    return round_numbers({
        "date": report_date,
        **({"covers": covers} if covers else {}),
        "signals": [
            {"name": name_of.get(s["ticker_id"]), "type": s["type"],
             "severity": s["severity"], **(s.get("evidence") or {})}
            for s in (signals_rows or [])
        ],
        "sentiment": [
            {"name": name_of.get(d["ticker_id"]), "avg": d["avg_sentiment"],
             "baseline": d["baseline"], "news_count": d["news_count"]}
            for d in (daily_rows or [])
        ],
    })


def build_report_prompt(payload):
    """그라운딩 프롬프트. 제공된 JSON 외의 수치·전망을 금지한다. (순수 함수)"""
    return (
        "너는 시장 뉴스 감정 브리핑을 쓰는 애널리스트다. "
        "아래 JSON 데이터만 근거로 한국어 마크다운 리포트를 작성하라.\n"
        "규칙:\n"
        "- 데이터에 없는 수치·전망·목표가·투자의견은 절대 쓰지 마라.\n"
        "- 각 언급 끝에 근거가 된 종목명을 괄호로 표기하라.\n"
        "- 발화된 시그널이 없으면 '감정 급변 시그널이 없습니다'라고 명시하라.\n"
        # 아침에 내보내는 프리마켓 브리핑이라 '오늘 장'은 아직 열리지 않았다.
        # covers 구간을 무시하고 오늘 장을 논평하면 없는 사실을 지어내는 것이다.
        "- covers 는 이 브리핑이 다루는 뉴스 구간이다. 그 구간을 벗어난 시점의 "
        "장세·등락을 논평하지 마라.\n"
        "- 매수/매도 등 투자 권유 표현을 쓰지 마라.\n"
        "- 검토 과정·자기점검 메모를 쓰지 말고 리포트 본문만 출력하라.\n"
        f"- 리포트는 `{REPORT_HEADING}` 제목으로 시작하라.\n\n"
        f"{json.dumps(payload, ensure_ascii=False)}"
    )


def _try_report_model(model, prompt):
    """한 모델로 리포트 본문을 받아낸다. (본문 또는 None, 마지막 일시적 오류 또는 None).

    생각을 끈 상태로 뽑는다. 두 가지 이유로 같은 모델에 다시 시도한다.
      - 503 과부하: 지수 백오프 후 재시도.
      - 리포트 형태가 아닌 응답: 바로 재시도(같은 프롬프트, 확률적 현상이므로).

    429(일일 한도 소진)는 예외다. 재시도 대상이 아니라 '이 모델은 오늘 끝났다'는
    신호라서 기다리지 않고 바로 넘긴다 — 2026-10-15 실행이 `Please retry in
    22h8m41s` 를 받고도 15·30·60·120초 백오프를 돌며 세 번을 더 헛쳤다. 그 대기는
    어떤 경우에도 한도를 되돌리지 못한다.

    비일시적 오류(400 등)는 모델을 바꿔도 같은 이유로 실패할 종류라 그대로 올린다.
    """
    for attempt in range(1, REPORT_ATTEMPTS + 1):
        try:
            candidate = strip_markdown_fence(
                _generate_text(model, prompt, max_tokens=6000,
                               disable_thinking=True,
                               timeout_ms=REPORT_TIMEOUT_MS))
        except Exception as e:
            if not _is_transient(e):
                raise
            if getattr(e, "code", None) == 429:
                print(f"[report] {model} 일일 한도 소진(429) — 기다리지 않고 넘어간다: {e}")
                return None, e
            if attempt == REPORT_ATTEMPTS:
                return None, e
            wait = REPORT_RETRY_SECONDS * (2 ** (attempt - 1))
            print(f"[report] {model} 일시적 오류({getattr(e, 'code', '?')}), {wait}초 뒤 "
                  f"재시도 ({attempt}/{REPORT_ATTEMPTS}): {e}")
            time.sleep(wait)
            continue
        if is_valid_report(candidate):
            return candidate, None
        print(f"[report] {model} 리포트 형태가 아닌 응답(시도 {attempt}): "
              f"{candidate.strip()[:120]!r}")
    return None, None


def generate_report_text(prompt):
    """REPORT_MODELS 를 순서대로 시도해 (본문, 쓰인 모델) 을 돌려준다.

    앞 모델이 제 몫의 시도를 다 쓰고도 리포트를 못 내면 다음 모델로 넘어간다.
    모두 실패하면 저장하지 않고 예외로 올린다 — 쓸 수 없는 본문으로 전날 리포트를
    덮어쓰는 것보다, 잡이 실패해서 눈에 띄는 쪽이 낫다.
    """
    last_error = None
    for idx, model in enumerate(REPORT_MODELS):
        if idx > 0:
            print(f"[report] 폴백 모델로 전환: {model}")
        text, err = _try_report_model(model, prompt)
        if text is not None:
            return text, model
        if err is not None:
            last_error = err
    if last_error is not None:
        raise last_error
    raise RuntimeError("리포트 형태의 응답을 받지 못했다 — 저장하지 않고 중단한다")


def build_report(tickers):
    """오늘 시그널 + 종목별 감정 집계만 근거로 리포트 생성."""
    sigs = get_sb().table("signals").select("*").eq("date", TODAY.isoformat()).execute().data
    daily = get_sb().table("sentiment_daily").select("*").eq("date", TODAY.isoformat()).execute().data
    name_of = {t["id"]: t["name"] for t in tickers}

    win_start, win_end = briefing_window()
    payload = build_report_payload(
        sigs, daily, name_of, TODAY.isoformat(),
        covers={"from": win_start.isoformat(), "to": win_end.isoformat()})
    prompt = build_report_prompt(payload)

    text, used_model = generate_report_text(prompt)

    # §2 면책 라벨을 결정론적으로 부착
    body = text.rstrip() + "\n\n" + REPORT_DISCLAIMER
    get_sb().table("reports").upsert({
        "date": TODAY.isoformat(), "scope": "market", "body_md": body,
        # 실제로 본문을 만든 모델을 적는다. 폴백이 걸린 날을 나중에 구분하려면
        # REPORT_MODEL 상수가 아니라 쓰인 모델이 남아야 한다.
        "model": used_model,
        "source_refs": [s["id"] for s in (sigs or [])],
    }, on_conflict="date,scope").execute()
    print(f"[report] 생성 완료 (model={used_model})")


# ======================================================================
# 7) 아침 브리핑 메일 알림
# ======================================================================
# 리포트가 저장된 뒤 Gmail 로 요약을 보낸다(보내는 사람 = 받는 사람 = 내 계정).
# 본문은 LLM 리포트를 옮기지 않고 시그널·집계 행에서 결정론적으로 만든다 — 리포트는
# 같은 숫자를 문장으로 풀어 쓴 것이라 폰 화면에는 길기만 하고(2천 자 넘음), LLM 이
# 실패한 날의 영향도 안 받는다.
#
# 보유 종목은 레포에 둘 수 없다(공개 레포, portfolio.json 은 커밋 금지). 그래서
# HOLDING_SYMBOLS 시크릿에 종목 코드만 콤마로 받는다 — 수량·평단은 넣지 않는다.
#
# 메일 설정이 없으면 조용히 건너뛴다. 전송이 실패해도 파이프라인은 실패로 만들지
# 않는다 — 리포트는 이미 저장됐고, 잡을 실패시켜도 가드 때문에 다시 돌지 않는다.
DASHBOARD_URL = "https://briefing-lake.vercel.app"
GMAIL_SMTP = ("smtp.gmail.com", 465)
HEADLINES_PER_SIGNAL = 2     # 보유 종목 시그널마다 붙일 헤드라인 수
SEVERITY_RANK = {"high": 0, "mid": 1, "low": 2}
WEEKDAYS_KO = "월화수목금토일"
DISCLAIMER_SHORT = "정보 제공 목적이며 투자 판단의 근거가 아닙니다."


def parse_holdings(raw: str) -> list:
    """'005930, 000660,aapl' -> ['005930', '000660', 'AAPL']. 순서 유지, 중복 제거. (순수 함수)

    항목 뒤에 붙은 목표가·손절가(':stop=..:target=..')는 떼고 코드만 돌려준다 —
    parse_alerts 가 따로 읽는다.
    """
    out = []
    for s in (raw or "").split(","):
        s = s.split(":", 1)[0].strip().upper()
        if s and s not in out:
            out.append(s)
    return out


# ----------------------------------------------------------------------
# 목표가 · 손절가 (HOLDING_SYMBOLS 에 함께 적는다)
#
#   HOLDING_SYMBOLS=005930:stop=170000:target=250000,TSLA,PLTR:target=200
#
# 대시보드 '내 자산 → 목표가·손절가 → 메일 알림 설정 복사'가 이 한 줄을 만들어 준다.
# 가격 단위는 종목이 거래되는 통화(국내 원, 해외 달러) — frontend/src/lib/alerts.ts 와
# 같은 규칙이다. 현재가는 서빙 API 의 /api/quotes 로 받는다(해외 종목 시세·환율까지
# 거기서 이미 처리하므로 같은 일을 두 번 짜지 않는다).
# ----------------------------------------------------------------------
ALERT_NEAR_PCT = 3.0         # frontend NEAR_PCT 와 같아야 한다
API_BASE = os.environ.get("BRIEFING_API_BASE", "https://briefing-6pzj.onrender.com")
KRX_CODE = re.compile(r"^\d{6}$")


def parse_alerts(raw: str) -> dict:
    """'005930:stop=170000:target=250000,TSLA' -> {'005930': {'stop': 170000.0, 'target': 250000.0}}.
    값이 없는 종목은 빠진다. 숫자가 아니거나 목표가 <= 손절가인 항목은 버린다. (순수 함수)"""
    out = {}
    for entry in (raw or "").split(","):
        parts = entry.strip().split(":")
        sym = parts[0].strip().upper()
        if not sym:
            continue
        setting = {}
        for kv in parts[1:]:
            key, _, val = kv.partition("=")
            key = key.strip().lower()
            if key not in ("stop", "target"):
                continue
            try:
                num = float(val.replace(",", "").strip())
            except ValueError:
                continue
            if num > 0:
                setting[key] = num
        if "stop" in setting and "target" in setting and setting["target"] <= setting["stop"]:
            continue
        if setting:
            out[sym] = setting
    return out


def evaluate_alert(price, target=None, stop=None, near_pct=ALERT_NEAR_PCT):
    """도달·근접 판정. 'target_hit' / 'stop_hit' / 'near_target' / 'near_stop' / None(감시 중).
    frontend evaluateAlert 와 같은 순서·경계. (순수 함수)"""
    if target is not None and price >= target:
        return "target_hit"
    if stop is not None and price <= stop:
        return "stop_hit"
    to_target = (target - price) / price * 100 if target is not None else None
    to_stop = (price - stop) / price * 100 if stop is not None else None
    near_t = to_target is not None and to_target <= near_pct
    near_s = to_stop is not None and to_stop <= near_pct
    if near_t and near_s:
        return "near_target" if to_target <= to_stop else "near_stop"
    if near_t:
        return "near_target"
    if near_s:
        return "near_stop"
    return None


def alert_prices(payload) -> dict:
    """/api/quotes 응답 → {종목: (종목 통화 현재가, 이름)}. 해외 종목은 원화 close 를
    환율로 되돌린다(환율이 없으면 뺀다). (순수 함수)"""
    fx = (payload or {}).get("fx_usdkrw")
    out = {}
    for q in (payload or {}).get("quotes") or []:
        sym = str(q.get("symbol") or "").upper()
        close = q.get("close")
        if not sym or close is None:
            continue
        if KRX_CODE.match(sym):
            out[sym] = (float(close), q.get("name") or sym)
        elif fx:
            out[sym] = (float(close) / float(fx), q.get("name") or sym)
    return out


def fmt_alert_price(value, symbol) -> str:
    if KRX_CODE.match(symbol or ""):
        return f"{round(value):,}원"
    return f"${value:,.2f}"


_ALERT_ORDER = {"target_hit": 0, "stop_hit": 0, "near_target": 1, "near_stop": 1}


def evaluate_alerts(alerts: dict, prices: dict) -> list:
    """설정된 종목마다 판정해 도달·근접만 돌려준다(급한 순). (순수 함수)
    항목: {symbol, name, status, price, target, stop}"""
    items = []
    for sym, setting in alerts.items():
        if sym not in prices:
            continue
        price, name = prices[sym]
        status = evaluate_alert(price, setting.get("target"), setting.get("stop"))
        if status:
            items.append({"symbol": sym, "name": name, "status": status, "price": price,
                          "target": setting.get("target"), "stop": setting.get("stop")})
    return sorted(items, key=lambda it: _ALERT_ORDER[it["status"]])


def _alert_line(it):
    """판정 한 건 → (종류, 글)."""
    sym, name = it["symbol"], it["name"]
    now = fmt_alert_price(it["price"], sym)
    if it["status"] == "target_hit":
        return ("alert_up", f"{name} 목표가 도달 — 현재 {now} (목표 {fmt_alert_price(it['target'], sym)})")
    if it["status"] == "stop_hit":
        return ("alert_down", f"{name} 손절가 도달 — 현재 {now} (손절 {fmt_alert_price(it['stop'], sym)})")
    if it["status"] == "near_target":
        gap = (it["target"] - it["price"]) / it["price"] * 100
        return ("item", f"{name} 목표가까지 +{gap:.1f}% — 현재 {now} (목표 {fmt_alert_price(it['target'], sym)})")
    gap = (it["price"] - it["stop"]) / it["price"] * 100
    return ("item", f"{name} 손절가까지 −{gap:.1f}% — 현재 {now} (손절 {fmt_alert_price(it['stop'], sym)})")


def fetch_alert_prices(symbols: list) -> dict:
    """서빙 API 에서 현재가를 받는다. 무료 인스턴스가 자고 있으면 깨우는 데 30~60초 걸린다."""
    import requests
    resp = requests.get(f"{API_BASE}/api/quotes", params={"symbols": ",".join(symbols)}, timeout=90)
    resp.raise_for_status()
    return alert_prices(resp.json())


def pick_headlines(news_rows, signal_type, n: int = HEADLINES_PER_SIGNAL) -> list:
    """시그널 방향으로 가장 강한 기사 제목 n개. (순수 함수)

    긍정 급변이면 감정이 높은 순, 부정 급변이면 낮은 순이다. 시그널의 '이유'를
    보여주려는 것이라 반대 방향 기사는 앞에 오면 안 된다.
    """
    rows = [r for r in (news_rows or []) if r.get("sentiment") is not None]
    rows.sort(key=lambda r: r["sentiment"], reverse=(signal_type == "sentiment_surge_pos"))
    return [r["title"] for r in rows[:n]]


def _signal_text(name, sig) -> str:
    ev = sig.get("evidence") or {}
    label = "긍정 급변" if sig["type"] == "sentiment_surge_pos" else "부정 급변"
    delta = ev.get("delta")
    delta_txt = f" ({delta:+.2f})" if delta is not None else ""
    return f"{name} {label} · {sig['severity']}{delta_txt}"


def _signal_sort_key(sig):
    delta = (sig.get("evidence") or {}).get("delta") or 0
    return (SEVERITY_RANK.get(sig["severity"], 9), -abs(delta))


def build_briefing(report_date, window, tickers, signals, daily,
                   holdings=(), news=(), late_at=None, alerts=(), alert_note=None) -> dict:
    """메일로 보낼 아침 브리핑. 제목과 본문 줄 목록을 돌려준다. (순수 함수)

    본문 줄은 (종류, 글) 쌍이다. 같은 줄을 평문과 HTML 두 가지로 그리기 위해서다.
    종류: title / sub / warn / heading / pos / neg / item / headline / text / blank
    - holdings: 보유 종목 코드. 비어 있으면 '내 보유 종목' 블록을 뺀다.
    - news: 보유 종목 시그널의 근거 기사(id, ticker_id, title, sentiment).
    - late_at: 예비 cron 으로 늦게 돈 날의 발송 시각(KST). 주면 제목과 본문 맨 위에
      경고를 단다 — 아침 트리거가 죽어도 메일은 계속 오니, 메일에서 티가 나야 한다.
    - alerts: evaluate_alerts 결과(목표가·손절가 도달·근접). 있으면 맨 위 블록으로,
      도달이 있으면 제목 앞에도 붙인다.
    - alert_note: 시세를 못 받아 판정을 못 했을 때 남길 한 줄.
    """
    by_id = {t["id"]: t for t in tickers}
    by_symbol = {t["symbol"]: t for t in tickers}
    sigs_of = {}
    for s in signals or []:
        sigs_of.setdefault(s["ticker_id"], []).append(s)
    daily_of = {d["ticker_id"]: d for d in (daily or [])}
    news_of = {}
    for n in news or []:
        news_of.setdefault(n["ticker_id"], []).append(n)

    def kind_of(sig):
        return "pos" if sig["type"] == "sentiment_surge_pos" else "neg"

    start, end = window
    day = f"{report_date:%m/%d}({WEEKDAYS_KO[report_date.weekday()]})"
    lines = [
        ("title", f"{day} 아침 브리핑"),
        ("sub", f"뉴스 구간 {start:%m/%d %H:%M} ~ {end:%m/%d %H:%M}"),
    ]
    if late_at is not None:
        lines += [("blank", ""),
                  ("warn", f"예비 스케줄로 늦게 실행됐습니다(발송 {late_at:%H:%M}, 정상은 07:15 전후). "
                           "아침 7시 외부 스케줄러(cron-job.org) 호출이 없었거나 그 실행이 "
                           "실패했습니다 — cron-job.org 실행 기록을 확인하세요.")]

    if alerts or alert_note:
        lines += [("blank", ""), ("heading", "목표가 · 손절가")]
        lines += [_alert_line(it) for it in alerts]
        if alert_note:
            lines.append(("text", alert_note))

    held_sig_count = 0
    if holdings:
        lines += [("blank", ""), ("heading", "내 보유 종목")]
        # 시그널이 걸린 종목을 위로. 나머지는 입력한 순서 그대로.
        ordered = sorted(holdings, key=lambda sym: sym not in by_symbol
                         or by_symbol[sym]["id"] not in sigs_of)
        for sym in ordered:
            t = by_symbol.get(sym)
            if t is None:
                lines.append(("item", f"{sym} 워치리스트 밖 (데이터 없음)"))
                continue
            tid = t["id"]
            if tid in sigs_of:
                for sig in sorted(sigs_of[tid], key=_signal_sort_key):
                    held_sig_count += 1
                    lines.append((kind_of(sig), _signal_text(t["name"], sig)))
                    for title in pick_headlines(news_of.get(tid), sig["type"]):
                        lines.append(("headline", title))
            elif tid in daily_of:
                d = daily_of[tid]
                base = d.get("baseline")
                base_txt = f", 기준 {base:+.2f}" if base is not None else ""
                lines.append(("item", f"{t['name']} 감정 {d['avg_sentiment']:+.2f}"
                                      f" (뉴스 {d['news_count']}건{base_txt})"))
            else:
                lines.append(("item", f"{t['name']} 새 뉴스 없음"))

    all_sigs = sorted(signals or [], key=_signal_sort_key)
    lines.append(("blank", ""))
    if all_sigs:
        lines.append(("heading", f"전체 시그널 {len(all_sigs)}건"))
        for sig in all_sigs:
            t = by_id.get(sig["ticker_id"])
            name = t["name"] if t else f"#{sig['ticker_id']}"
            lines.append((kind_of(sig), _signal_text(name, sig)))
    else:
        lines.append(("text", "감정 급변 시그널이 없습니다."))

    subject = f"☀️ {day} 아침 브리핑 · 시그널 {len(all_sigs)}건"
    if held_sig_count:
        subject += f" (보유 {held_sig_count})"
    hit_tags = []
    if any(it["status"] == "target_hit" for it in alerts):
        hit_tags.append("[목표가 도달]")
    if any(it["status"] == "stop_hit" for it in alerts):
        hit_tags.append("[손절가 도달]")
    if hit_tags:
        subject = " ".join(hit_tags) + " " + subject
    if late_at is not None:
        subject = "⚠️ [지연] " + subject
    return {"subject": subject, "lines": lines}


_TEXT_PREFIX = {"title": "☀️ ", "warn": "⚠️ ", "heading": "■ ", "pos": "🔺 ", "neg": "🔻 ",
                "alert_up": "▲ ", "alert_down": "▼ ", "item": "· ", "headline": "   - "}


def render_text(briefing) -> str:
    """평문 본문(HTML 을 못 보는 메일 앱용). (순수 함수)"""
    body = [_TEXT_PREFIX.get(k, "") + s for k, s in briefing["lines"]]
    body += ["", f"대시보드: {DASHBOARD_URL}", f"⚠️ {DISCLAIMER_SHORT}"]
    return "\n".join(body)


_HTML_STYLE = {
    "title": "font-size:20px;font-weight:700;margin:0 0 4px",
    "sub": "color:#6b7280;font-size:13px;margin:0",
    "warn": "background:#fef3c7;color:#92400e;font-size:13px;margin:12px 0 0;"
            "padding:10px 12px;border-radius:6px",
    "heading": "font-size:15px;font-weight:700;margin:20px 0 8px;"
               "padding-bottom:4px;border-bottom:1px solid #e5e7eb",
    "pos": "color:#dc2626;font-weight:600;margin:6px 0 2px",   # 국내 관례: 상승=빨강
    "neg": "color:#2563eb;font-weight:600;margin:6px 0 2px",
    "alert_up": "color:#dc2626;font-weight:700;margin:6px 0",
    "alert_down": "color:#2563eb;font-weight:700;margin:6px 0",
    "item": "margin:4px 0",
    "headline": "color:#4b5563;font-size:13px;margin:2px 0 2px 16px",
    "text": "color:#6b7280;margin:4px 0",
}
# 제목·항목 구분은 스타일이 맡으므로, HTML 에는 방향 표시와 헤드라인 기호만 남긴다.
_HTML_PREFIX = {"title": "☀️ ", "warn": "⚠️ ", "pos": "▲ ", "neg": "▼ ",
                "alert_up": "▲ ", "alert_down": "▼ ", "headline": "– "}


def render_html(briefing) -> str:
    """HTML 본문. 메일 앱은 <style> 을 버리는 곳이 많아 인라인 스타일만 쓴다. (순수 함수)"""
    parts = []
    for kind, s in briefing["lines"]:
        if kind == "blank":
            continue
        prefix = _HTML_PREFIX.get(kind, "")
        parts.append(f'<p style="{_HTML_STYLE[kind]}">{html.escape(prefix + s)}</p>')
    parts.append(f'<p style="margin:24px 0 4px"><a href="{DASHBOARD_URL}" '
                 f'style="color:#2563eb">대시보드에서 자세히 보기 →</a></p>')
    parts.append(f'<p style="color:#9ca3af;font-size:12px;margin:0">{DISCLAIMER_SHORT}</p>')
    return ('<div style="font-family:-apple-system,\'Apple SD Gothic Neo\',sans-serif;'
            'max-width:560px;color:#111827;line-height:1.5">' + "".join(parts) + "</div>")


def send_gmail(address: str, app_password: str, to: str, subject: str,
               text: str, html_body: str):
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = address
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL(*GMAIL_SMTP, timeout=30) as smtp:
        # login() 은 PLAIN 이 535 로 거절되면 LOGIN 으로 다시 시도하는데, Gmail 은
        # 그 사이 연결을 끊는다. 그러면 '비밀번호 틀림'이 SMTPServerDisconnected 로
        # 가려져 로그만 봐서는 원인을 알 수 없다. PLAIN 한 번만 시도해 535 를 그대로 올린다.
        smtp.ehlo()
        smtp.user, smtp.password = address, app_password
        smtp.auth("PLAIN", smtp.auth_plain)
        smtp.send_message(msg)


def notify_briefing(tickers):
    """오늘 시그널·집계로 브리핑을 만들어 메일로 보낸다."""
    address = os.environ.get("GMAIL_ADDRESS")
    # 앱 비밀번호는 4자리씩 띄어서 보여 주는데, 그대로 붙여 넣어도 되게 공백을 뺀다.
    app_password = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    if not address or not app_password:
        print("[notify] GMAIL_ADDRESS/GMAIL_APP_PASSWORD 가 없어 건너뜀")
        return
    to = os.environ.get("BRIEFING_EMAIL_TO") or address
    try:
        today = TODAY.isoformat()
        sigs = get_sb().table("signals").select("*").eq("date", today).execute().data
        daily = get_sb().table("sentiment_daily").select("*").eq("date", today).execute().data
        holdings_raw = os.environ.get("HOLDING_SYMBOLS", "")
        holdings = parse_holdings(holdings_raw)

        # 목표가·손절가: 시세를 못 받아도 메일은 보낸다(판정만 빠졌다고 적는다).
        alert_settings = parse_alerts(holdings_raw)
        alert_items, alert_note = [], None
        if alert_settings:
            try:
                alert_items = evaluate_alerts(alert_settings,
                                              fetch_alert_prices(list(alert_settings)))
            except Exception as e:
                print(f"::warning::[notify] 목표가·손절가 시세 조회 실패: {type(e).__name__}: {e}")
                alert_note = "시세를 받지 못해 이번엔 목표가·손절가를 확인하지 못했어요."

        held_ids = {t["id"] for t in tickers if t["symbol"] in holdings}
        news_ids = [nid for s in (sigs or []) if s["ticker_id"] in held_ids
                    for nid in (s.get("evidence") or {}).get("news_ids", [])]
        news = get_sb().table("news").select("id,ticker_id,title,sentiment") \
            .in_("id", news_ids).execute().data if news_ids else []

        # 예비 cron(schedule)으로 돌았다는 건 아침 dispatch 가 없었거나 실패했다는 뜻이다.
        # 2026-10-30 이후 외부 스케줄러가 끊겼는데 메일은 저녁에 계속 와서 3주간 몰랐다.
        # GITHUB_EVENT_NAME 은 Actions 가 넣어 주는 기본 환경변수다(로컬에선 없음).
        late_at = None
        if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
            late_at = datetime.now(KST)
            print("::warning::[notify] 예비 cron 으로 실행됨 — 아침 외부 스케줄러 호출을 확인하세요")
        briefing = build_briefing(TODAY, briefing_window(), tickers, sigs, daily,
                                  holdings, news, late_at=late_at,
                                  alerts=alert_items, alert_note=alert_note)
        send_gmail(address, app_password, to, briefing["subject"],
                   render_text(briefing), render_html(briefing))
        print(f"[notify] 메일 전송 완료: {briefing['subject']}")
    except Exception as e:
        print(f"::warning::[notify] 메일 전송 실패 — 리포트는 저장됐다: "
              f"{type(e).__name__}: {e}")


# ======================================================================
# 중복 실행 가드 (DB 직접 확인)
# ======================================================================
# 워크플로의 셸 가드(.github/workflows/pipeline.yml)는 Render 서빙 API 로 오늘 리포트를
# 확인한다. 그 API 가 429(레이트리밋)·5xx 를 돌려주면 가드가 '오늘 리포트 없음'으로
# 오판해 파이프라인을 다시 돌린다. 메일이 붙은 뒤로는 그것이 곧 중복 발송이었다 —
# 2026-12-29 하루에 429 세 번으로 네 통이 나갔고, 18:06 예비 cron 은 리포트를
# flash-lite 로 덮어쓴 뒤 지연 메일까지 보냈다.
#
# 그래서 GitHub Actions 에서 돌 때는 시작하자마자 reports 테이블을 Supabase 에서
# 직접 한 번 더 본다. 서빙 API 와 달리 레이트리밋이 없고, 이미 있는 날은 아무것도
# 쓰지 않고 끝내므로 리포트 덮어쓰기와 메일 재발송이 모두 막힌다.
def workflow_force_requested(event_path: str | None = None) -> bool:
    """workflow_dispatch 의 force 입력이 true 였는지. (GITHUB_EVENT_PATH 페이로드를 읽는다)

    schedule 이벤트처럼 inputs 가 없거나 로컬 실행이면 False 다. 파일을 읽지 못해도
    False — 판정을 못 하면 중복 발송을 하지 않는 쪽으로 기운다.
    """
    path = event_path if event_path is not None else os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            event = json.load(f)
    except (OSError, ValueError):
        return False
    force = (event.get("inputs") or {}).get("force")
    return str(force).strip().lower() == "true"


def today_report_exists(report_date=None) -> bool:
    """오늘(scope=market) 리포트가 reports 에 이미 저장돼 있는지 DB 에서 직접 확인한다."""
    d = (report_date or TODAY).isoformat()
    rows = (get_sb().table("reports").select("date")
            .eq("scope", "market").eq("date", d).limit(1).execute().data)
    return bool(rows)


def skip_if_already_briefed(env=None, report_date=None) -> bool:
    """GitHub Actions 실행이고 force 가 아니며 오늘 리포트가 이미 있으면 True.

    True 면 main() 이 수집·LLM·메일을 모두 건너뛰고 끝낸다. 로컬 실행(로컬에서 직접
    재생성하거나 --notify-only 를 쓰는 경우)은 이 가드를 타지 않는다.
    """
    env = os.environ if env is None else env
    if env.get("GITHUB_ACTIONS") != "true":
        return False
    if workflow_force_requested(env.get("GITHUB_EVENT_PATH")):
        return False
    return today_report_exists(report_date)


# ======================================================================
def main(notify_only=False):
    tickers = get_sb().table("tickers").select("*").eq("active", True).execute().data
    if not tickers:
        print("워치리스트가 비어있음. tickers 테이블에 종목을 먼저 넣으세요.")
        return
    if notify_only:
        # 이미 저장된 오늘 데이터로 알림만 다시 보낸다(설정 확인용, LLM 호출 없음).
        notify_briefing(tickers)
        return
    if skip_if_already_briefed():
        print("[guard] 오늘 리포트가 이미 있다 — 중복 실행이므로 건너뛴다(다시 만들려면 force 입력).")
        return
    collect_prices(tickers)
    new_items = collect_news(tickers)
    enrich_news(new_items)
    aggregate_and_signal(tickers)
    build_report(tickers)
    notify_briefing(tickers)
    print("파이프라인 완료.")


if __name__ == "__main__":
    main(notify_only="--notify-only" in sys.argv)
