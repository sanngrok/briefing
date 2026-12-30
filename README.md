# 금융/트렌드 AI 시그널 리포트 플랫폼

국내 주식 시세와 뉴스를 평일 장마감 후 자동 수집하고, LLM으로 뉴스 감정을 분석해
**감정 급변 시그널**을 탐지한 뒤, 일일 리포트를 생성해 대시보드로 보여주는
백그라운드 데이터 파이프라인 플랫폼입니다.

> ⚠️ **정보 제공 목적이며 투자 판단의 근거가 아닙니다.** 공개 데이터만 사용합니다.

---

## 아키텍처 (읽기/쓰기 2-레이어 분리)

```
[레이어 A] GitHub Actions cron (평일 장마감 후)
   fetch(시세·뉴스) → LLM 감정/태그 → 감정 집계 → 급변 시그널 → LLM 리포트
        │ write
        ▼
   Supabase (Postgres)
        ▲ read only
        │
[레이어 B] FastAPI (Fly/Render) ── 읽기 전용
        │ JSON
        ▼
[레이어 C] Vercel 프론트 (차트·시그널 카드·리포트)
```

- **파이프라인(쓰기)** 과 **서빙 API(읽기)** 는 분리된 서비스로 배포합니다.
- 무료 인스턴스가 슬립해도 스케줄 잡은 독립적으로 실행됩니다.

### 배포 주소 (운영 중)

| 레이어 | 위치 | 주소 |
|---|---|---|
| A. 파이프라인 | GitHub Actions | `.github/workflows/pipeline.yml` (평일 07:00 KST, 프리마켓 브리핑) |
| B. 서빙 API | Render | https://briefing-6pzj.onrender.com ([/docs](https://briefing-6pzj.onrender.com/docs)) |
| C. 프론트엔드 | Vercel | https://briefing-lake.vercel.app |

> Render 무료 티어는 15분 미사용 시 슬립하므로, 첫 요청은 응답까지 30~60초 걸릴 수 있습니다.

---

## 저장소 구조

```
briefing/
├── db/
│   └── schema.sql          # Supabase DDL (tickers/prices/news/sentiment_daily/signals/reports)
├── pipeline/               # 레이어 A — 쓰기 전용 파이프라인 잡
│   ├── pipeline.py         # 수집 → 감정 → 집계 → 시그널 → 리포트 오케스트레이터
│   └── requirements.txt
├── api/                    # 레이어 B — 읽기 전용 FastAPI (M6)
├── frontend/               # 레이어 C — Vercel React(TS) 대시보드 (M7)
│   └── src/lib/portfolio.ts    # 내 포트폴리오 계산·저장 순수 함수 (M10)
├── tools/                  # 내 PC 전용 유틸 (레포에 배포되지 않음)
│   └── toss_sync.py        # 토스증권 잔고 → portfolio.json (M11)
├── .github/workflows/      # cron 파이프라인 워크플로우 (M8)
├── .env.example            # 환경변수 문서 (실제 값 없음)
└── README.md
```

---

## 환경변수

| 이름 | 용도 | 발급처 |
|---|---|---|
| `SUPABASE_URL` / `SUPABASE_KEY` | DB 저장/조회 | Supabase (파이프라인=service_role) |
| `GEMINI_API_KEY` | 감정분석/리포트 | Google AI Studio (무료 티어) |
| `NAVER_CLIENT_ID` / `NAVER_CLIENT_SECRET` | 뉴스 검색 | 네이버 개발자센터 |
| `GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD` / `HOLDING_SYMBOLS` | 아침 브리핑 메일 (선택) | Google 계정 앱 비밀번호 |

- 로컬: `.env.example` → `.env` 복사 후 값 입력 (`.env` 는 커밋 금지).
- 잡: GitHub repo Secrets. 서빙: Fly/Render 환경변수. 프론트: Vercel 환경변수.

---

## DB 준비 (M1)

1. **스키마 적용** — Supabase 프로젝트에서 아래 중 한 방법으로 [db/schema.sql](db/schema.sql) 실행:
   - Supabase 대시보드 → **SQL Editor** → `schema.sql` 내용 붙여넣기 → Run
   - 또는 psql: `psql "<connection-string>" -f db/schema.sql`
   - `create table if not exists` 라서 여러 번 실행해도 안전합니다.
2. **워치리스트 시드** — 환경변수(`SUPABASE_URL`, `SUPABASE_KEY`) 설정 후:
   ```bash
   cd pipeline
   python seed_tickers.py                  # 시총 상위 20 + (있으면) 내 보유 종목
   python seed_tickers.py --no-portfolio   # 시총 상위 20 만
   ```
   - `symbol` UNIQUE 기준 upsert → **재실행해도 중복이 쌓이지 않습니다**(멱등).
   - 기본 시드: KRX 시가총액 상위 20 종목 (`SEED_TICKERS` 에서 수정).
   - `portfolio.json` 이 있으면 **내 보유 종목도 자동으로 워치리스트에 들어갑니다**
     (아래 [내 보유 종목 워치리스트 반영](#내-보유-종목-워치리스트-반영) 참고).
   - ⚠️ 목록에 없는 종목은 `active=False` 로 내려갑니다. 행을 지우지는 않으므로
     과거 시세·뉴스는 남습니다.

---

## 로컬 실행 (파이프라인)

```bash
cd pipeline
python -m venv .venv
# Windows PowerShell:  .venv\Scripts\Activate.ps1
# macOS/Linux:         source .venv/bin/activate
pip install -r requirements.txt

# 환경변수 로드 후 실행
python pipeline.py
```

> 외부 클라이언트(Supabase/Gemini)는 **지연 생성**되므로, 키가 없어도 개별 단계를
> 검증할 수 있습니다. 예: 시세 수집은 키 없이 아래로 확인 가능합니다.

**시세 수집 검증 (키 불필요, M2)**
```bash
cd pipeline
pip install pykrx
python check_prices.py              # 시드 종목 전체의 최근 영업일 시세 출력
python check_prices.py 005930       # 특정 종목만
```
주말·공휴일에도 최근 영업일 데이터를 실제 체결일 기준으로 가져옵니다.

**단위 테스트 (키 불필요, M3~)**
```bash
cd pipeline
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```
뉴스 파싱(`parse_news_item`)·감정 JSON 파싱(`parse_sentiment`)과
시그널 판정(`decide_signal`/`classify_severity`/`compute_baseline`, §7 규칙)을
순수 함수로 검증합니다. 경계값(임계치·최소 기사 수·심각도 구간)을 포함합니다.
(네이버/Gemini 실제 호출은 키 연동 후 파이프라인 전체 실행으로 확인)

---

## 서빙 API (레이어 B, 읽기 전용)

FastAPI. Supabase 를 **읽기만** 하며 CORS 는 프론트 도메인만, GET 만 노출합니다.

**엔드포인트**
| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/health` | 헬스체크 |
| GET | `/api/reports/latest` | 최신 리포트 |
| GET | `/api/reports/{date}` | 특정일 리포트 |
| GET | `/api/tickers/{symbol}/metrics?from=&to=` | 종목 시세·감정 시계열 |
| GET | `/api/signals?date=&severity=` | 시그널 목록(필터) |
| GET | `/api/news?limit=&direction=&symbol=&date=` | 주요 뉴스(감정 강도 순). `direction=good/bad` 로 한쪽만 추리면 **그 방향 안에서** 강한 순으로 뽑는다 |
| GET | `/api/quotes?symbols=&date=` | 최근 영업일 종가·등락률(포트폴리오 평가용). `date` 미지정 + 평일 09:00~18:00 KST 면 네이버 금융 실시간(비공식) 값으로 덮어쓰고, DB 시세가 없는 국내 종목도 채운다. 해외 종목은 시간대와 무관하게 네이버 해외 시세로 원화 환산해 채운다. `live: true` 는 실제로 장이 열려 있을 때만 |

**로컬 실행 / 테스트**
```bash
pip install -r api/requirements-dev.txt
uvicorn api.main:app --reload      # http://127.0.0.1:8000/docs (Swagger)
python -m pytest api/tests -v      # Supabase 없이 라우팅·검증·404/422 검증
```
> 환경변수: `SUPABASE_URL`, `SUPABASE_KEY`(읽기=anon 권장), `CORS_ORIGINS`(콤마 구분).
> 테스트는 `dependency_overrides` 로 가짜 repo 를 주입해 실제 DB 없이 돌아갑니다.

---

## 프론트엔드 (레이어 C, Vercel)

Vite + React + TypeScript + Recharts. severity 색상 시그널 카드 + 종가·감정 시계열 차트 +
react-markdown 리포트. 면책 문구는 리포트 본문 끝에 파이프라인이 결정론적으로
붙이므로(`REPORT_DISCLAIMER`), 화면에서는 리포트 안에 표시된다(하드룰 §2).

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173 (개발 서버)
npm run build      # tsc 타입체크 + 프로덕션 번들(dist/)
npm test           # vitest — 포트폴리오 순수 함수 단위 테스트
```
> 환경변수 `VITE_API_BASE` 로 백엔드 주소 주입(기본 `http://127.0.0.1:8000`).
> 백엔드가 없어도 앱은 기동하며 각 섹션은 빈 상태/에러 안내로 gracefully 처리됩니다.

### 내 포트폴리오 (보유 종목 관리)

대시보드에서 보유 종목을 직접 입력해 **평가손익·수익률·비중**을 확인합니다.

- **입력**: 종목코드 · 종목명 · 수량 · 평균 매입가 · 메모. 워치리스트 종목코드를 넣으면
  종목명이 자동으로 채워지고(`datalist` 자동완성), `5930` 처럼 앞자리 0 을 빼도 `005930` 으로 정규화됩니다.
- **평가**: `/api/quotes` 의 최근 영업일 종가로 평가금액 · 평가손익 · 수익률 · 비중 · 전일 대비 손익을 계산합니다.
  시세를 못 구한 종목은 "시세 없음"으로 표시되고 **수익률 분모에서 제외**됩니다
  (해외 티커, 그리고 장 시간 밖의 워치리스트 밖 종목).
- **준실시간(장중)**: pykrx/KRX 는 당일 시세를 저녁 6시 이후에야 확정해서 주기 때문에, 장마감 후
  하루 1회 도는 파이프라인만으로는 장중에 전일 종가로 멈춰 있습니다. 그래서 프론트가 15초마다
  `/api/quotes` 를 다시 부르고, 백엔드는 평일 09:00~18:00 KST(정규장+시간외 단일가)엔 네이버 금융의
  비공식 실시간 API로 종가·등락률을 덮어씁니다(`api/live_quotes.py`). 이 시간대엔 하단에
  "실시간(장중)"으로 표시되고, 그 외엔 기존처럼 "OOOO 종가 기준"입니다. 비공식 API라 실패하면
  조용히 DB 종가로 폴백합니다.
- **워치리스트 밖 보유 종목도 장중엔 시세가 붙습니다**: DB 시세 행이 없는 국내 종목은 네이버
  실시간 값만으로 채워서 내려줍니다(종목명도 네이버에서 가져오고, 날짜는 오늘). 워치리스트에
  넣지 않아도 장중 평가가 되고, 넣은 당일처럼 시세 이력이 아직 없을 때도 비어 보이지 않습니다.
  장 시간 밖에는 여전히 "시세 없음"입니다 — 그때는 DB 가 유일한 출처이기 때문입니다.
- **해외(미국) 종목도 시세가 붙습니다**: 네이버 금융 해외 시세(비공식)로 채우며, **당일
  USD/KRW 환율로 원화 환산**해서 내려줍니다(대시보드 합계가 원화 기준이라). 환율을 못 구하면
  통화가 뒤섞이므로 아예 내리지 않고 "가져온 시세" 폴백으로 둡니다.
  국내와 달리 **시간대로 거르지 않습니다** — 미국 장은 한국 새벽이라 낮에 물으면 늘 마감
  상태지만, 그때 받는 직전 종가도 가져오기 스냅샷보다는 최신이기 때문입니다.
  등락률은 종목 자체의 달러 기준 값이라 환율 변동은 반영되지 않습니다.
- **폴링은 장 시간에만**: 장 시간 밖이거나 탭이 가려져 있으면 `/api/quotes` 를 아예 부르지
  않습니다(`src/lib/market.ts`). 그때는 값이 변하지도 않는데 요청이 계속 가면 Render 무료
  인스턴스가 잠들지 못해 월 사용 시간만 소모합니다. 탭으로 돌아오면 즉시 한 번 갱신합니다.
  **해외 종목을 보유 중이면 미국 정규장(평일 09:30~16:00 ET)에도 폴링합니다** — 한국 시간으로는
  서머타임에 따라 22:30~05:00(겨울)/21:30~04:00(여름)으로 밀리는데, 표준시 이름으로 판정해
  브라우저가 알아서 처리하게 했습니다.
- **추가 매수**: 이미 담긴 종목을 다시 추가하면 수량가중 평단으로 합쳐집니다(물타기).
- **시그널 연동**: 보유 종목에 감정 급변 시그널이 발화되면 행에 배지가 붙고 상단에 요약이 뜹니다.
- **저장 위치**: 개인 매매 정보이므로 **브라우저 localStorage 에만** 저장되며 서버로 전송되지 않습니다.
  덕분에 서빙 API 는 읽기 전용(하드룰 §4)을 유지합니다. 기기 간 이전은 JSON **내보내기/가져오기**로 합니다.
- **자산 추이**: 하루 한 점(총 평가금액·매입금액)을 쌓아 1주/1개월/3개월/전체 그래프로 보여줍니다.
  점은 ① 사이트를 열어 모든 보유 종목에 시세가 붙었을 때(같은 날은 덮어씀) ② `toss_sync.py` 가
  돌 때(`portfolio.json` 의 `history` 에 누적 → 가져오기 시 합침) 생깁니다. 매입금액을 점선으로
  같이 그려서, 평가금액이 오른 게 수익 때문인지 추가 매수 때문인지 가를 수 있습니다.
  역시 브라우저에만 저장됩니다(`src/lib/history.ts`).
- **목표가 · 손절가**: 보유 종목마다 걸어 두면 도달·근접(3% 이내)을 내 자산 화면과 메뉴 배지로
  보여주고, 허용하면 사이트가 열려 있는 동안 **브라우저 알림**을 띄웁니다(종목·종류별 하루 1회).
  가격은 종목 통화 기준(국내 원, 해외 달러 — 환율만 움직여 울리지 않게). 보유 목록과 따로 저장해
  토스 동기화 파일을 다시 가져와도 지워지지 않습니다(`src/lib/alerts.ts`).
  **아침 메일**에도 받으려면 '메일 알림 설정 복사' 버튼이 만든 한 줄을 시크릿 `HOLDING_SYMBOLS` 에
  넣으세요(아래 메일 절 참고).

> 계산 로직(`src/lib/portfolio.ts`, `history.ts`, `alerts.ts`)과 장 시간 판정(`src/lib/market.ts`)은
> 순수 함수로 분리돼 `npm test` 로 고정되어 있습니다.

---

## 증권사 연동 (토스증권 Open API, 내 PC 전용)

보유 종목을 손으로 입력하는 대신 **실제 계좌 잔고를 읽어와** 대시보드에 넣을 수 있습니다.

```
[내 PC] tools/toss_sync.py ──(토스증권 Open API)──> portfolio.json
                                                      │ '가져오기'
                                                      ▼
                                          [대시보드] 내 브라우저에만 저장
```

**왜 서버가 아니라 내 PC 인가** — 증권사 Client ID/Secret 은 조회뿐 아니라 **주문까지 나가는
자격증명**입니다. 이 대시보드는 로그인이 없는 공개 페이지라, 서버에서 잔고를 내려주면 누구나
볼 수 있습니다. 그래서 키는 내 PC 의 `.env` 에만 두고, 서빙 API 는 계속 읽기 전용으로 둡니다.

**준비**
1. 토스증권 앱 → 전체 → **Open API** → 신청 (Client ID/Secret 발급, 앱에서만 재확인 가능)
2. `.env` 에 `TOSS_CLIENT_ID` / `TOSS_CLIENT_SECRET` 입력 (`.env` 는 `.gitignore`)

**실행**
```bash
pip install -r tools/requirements.txt

python tools/toss_sync.py                   # portfolio.json 생성
python tools/toss_sync.py --list-accounts   # 계좌 목록 확인 (번호는 마스킹)
python tools/toss_sync.py --account-no 12345678901
python tools/toss_sync.py --include-us      # 해외(USD) 종목까지 포함
```
그다음 대시보드 **내 포트폴리오 → 가져오기** 에서 생성된 파일을 선택하면 반영됩니다.

- 호출하는 것은 `GET /oauth2/token` · `/api/v1/accounts` · `/api/v1/holdings` **세 개뿐**입니다.
  주문 엔드포인트는 스크립트 어디에서도 부르지 않습니다.
- 해외 종목은 **달러 그대로** 저장되고(`currency: "USD"`), 대시보드가 현재 환율로
  환산해 보여줍니다. 평단과 현재가가 같은 환율로 환산되므로 **수익률이 증권사 화면과
  일치**합니다. 동기화 시점 환율(`fxAtImport`)은 대시보드가 현재 환율을 못 구했을 때의
  폴백으로 함께 저장됩니다.
- 기본값은 **국내(KRW) 종목만**입니다. 대시보드 합계가 원화 기준이라 환산 없이 달러 종목을
  섞으면 매입금액 합계의 통화가 뒤섞이기 때문입니다. `--include-us` 를 주면 당일 USD/KRW
  환율(공개 API [frankfurter.app](https://frankfurter.app), 인증 정보 없이 호출)로 원화 환산해
  포함합니다 — 환율을 못 구하면 이번에도 국내 종목만 저장합니다.
- 해외 종목(그리고 워치리스트 밖 국내 종목)은 토스가 함께 내려주는 현재가·등락률을
  `importedClose`/`importedChangePct` 로 같이 저장합니다. 대시보드는 `/api/quotes` 시세를
  우선하고, 없을 때만 이 값을 "가져온 시세"로 표시합니다 — **가져오기 시점 스냅샷**이라
  다시 동기화하기 전까지는 갱신되지 않습니다. 다만 이제 `/api/quotes` 가 해외 종목도
  내려주므로(아래 참고), 이 폴백이 쓰이는 경우는 네이버가 모르는 종목 정도로 줄었습니다.
- 산출물 `portfolio.json` 은 실제 보유 정보라 `.gitignore` 에 들어 있습니다.
- 계좌번호는 로그에 `1234***8901` 로 마스킹되고, 키·토큰은 출력되지 않습니다.

```bash
python -m pytest tools/tests -v   # 변환 로직 단위 테스트 (키·네트워크 불필요)
python tools/toss_sync.py --dump-raw   # 토스가 주는 원본 필드 확인 (공유 주의)
```

### 동기화 자동 실행 (macOS launchd)

평일 장마감 후 `portfolio.json` 이 자동으로 갱신되게 할 수 있습니다.

```bash
./tools/install_launchd.sh              # 등록 (.venv 의 python 사용)
./tools/install_launchd.sh --uninstall  # 해제
```

- **평일 16:30** 에 `toss_sync.py --include-us` 가 돕니다(장 마감 15:30 뒤 체결 정리 시간을 둠).
- 로그: `tools/logs/tosssync.log` (보유 종목이 남으므로 `.gitignore` 대상입니다).
- **실패하면 macOS 알림**이 뜹니다(`--notify-on-error`). 자동 실행은 조용히 실패하는 게
  가장 나쁩니다 — 특히 이 API 는 **등록한 IP 에서만** 호출을 받는데 가정용 공인 IP 는
  수시로 바뀝니다(실측: 같은 날 4시간 만에 바뀌어 403). 알림이 뜨면 토스 앱 → Open API
  에서 현재 IP 를 다시 등록하세요.
- 플리스트가 **셸을 거치지 않고 파이썬을 직접** 실행하는 이유: macOS 는 `~/Documents` 를
  보호 폴더로 다뤄서, launchd 가 `/bin/bash` 로 그 안의 스크립트를 열면
  `Operation not permitted`(종료 코드 126)로 막힙니다.
- 지금 한 번 돌려보기: `launchctl kickstart -k gui/$(id -u)/com.briefing.tosssync`
- 등록 확인: `launchctl list | grep briefing`

> ⚠️ **파일만 자동으로 갱신됩니다.** 대시보드 반영은 여전히 **가져오기**를 눌러야 합니다 —
> 보유 정보가 브라우저 `localStorage` 에만 있기 때문입니다(하드룰 §4). 완전 자동화는
> 인증(Supabase Auth)과 쓰기 엔드포인트가 생긴 뒤의 일입니다.
>
> 맥이 꺼져 있거나 잠들어 있으면 그 시각 실행은 건너뜁니다(깨어날 때 한 번 보충 실행됩니다).

> 토스증권 Open API 문서: https://developers.tossinvest.com/docs

---

## 내 보유 종목 워치리스트 반영

포트폴리오에 담은 종목이 워치리스트 밖이면 시세·뉴스를 수집하지 않아 대시보드에
**"시세 없음"** 으로 뜹니다. 아래처럼 워치리스트에 넣으면 평가가 됩니다.

```bash
python tools/toss_sync.py          # 1) 보유 종목 -> portfolio.json (레포 루트)
cd pipeline
python seed_tickers.py             # 2) portfolio.json 을 찾아 워치리스트에 합침
```

- `portfolio.json` 은 **자동으로 찾습니다** (`./portfolio.json`, `../portfolio.json`).
  경로를 직접 주려면 `--portfolio ~/portfolio.json`, 넣지 않으려면 `--no-portfolio`.
- 대시보드 **내보내기**로 받은 파일도 같은 형식이라 그대로 쓸 수 있습니다
  (토스 연동 없이 손으로 입력한 경우).
- 이미 시드에 있는 종목은 **시드 쪽 설정을 유지**합니다. 시드의 뉴스 검색어는 실제
  검색 결과를 확인해 넣은 값이라, 자동 추출한 종목명보다 정확하기 때문입니다.
- 해외 티커(`AAPL` 등)는 제외됩니다. 워치리스트는 pykrx 기반이라 KRX 6자리 코드만 받습니다.

**⚠️ 추가된 종목의 뉴스 검색어를 확인하세요.** 자동으로 종목명을 검색어로 쓰는데,
회사와 무관한 기사가 섞이면 그 종목의 감정 점수가 통째로 오염됩니다
(시드의 `기아` → `기아차` 주석이 그 사례). 부적절하면 `seed_tickers.py` 의
`PORTFOLIO_ALIAS_OVERRIDES` 에 검색어를 넣으세요:

```python
PORTFOLIO_ALIAS_OVERRIDES = {
    "000270": ["기아차", "기아 자동차", "Kia"],
}
```

> 반영 직후에는 아직 시세 이력이 없습니다. **다음 파이프라인 실행(평일 아침 07:00 KST)**
> 이후부터 시세·뉴스가 쌓이고, 감정 급변 시그널은 기준선(직전 5영업일)이 생긴 뒤
> 발화합니다. 바로 확인하려면 Actions 탭에서 `daily-pipeline` 을 수동 실행하세요.

---

## 자동화 (GitHub Actions, 레이어 A 실행)

[.github/workflows/pipeline.yml](.github/workflows/pipeline.yml) 이 파이프라인을 실행합니다.

- **주 트리거**: 외부 스케줄러가 평일 07:00 KST 에 `workflow_dispatch` 를 호출 (아래 참조).
- **그물**: `cron: '0 2 * * 1-5'` = 02:00 UTC = **11:00 KST**. 외부 스케줄러가 죽었을 때
  늦게라도 그날 리포트가 남게 하는 용도입니다.
- **중복 실행 가드**: 트리거가 무엇이든 **오늘 리포트가 아직 없을 때만** 파이프라인을
  돌립니다(가드 스텝). 조건 없이 돌리면 아침에 만든 리포트를 같은 구간으로 다시 만들어
  Gemini 쿼터를 더 쓰고, 아침 브리핑 메일도 또 보냅니다.
  셸 가드는 판정을 못 하면(API 가 자고 있거나 5xx·429) 건너뛰지 않고 실행합니다.
  그 오판을 막기 위해 파이프라인(`pipeline.py`)이 GitHub Actions 에서 돌 때는 시작하자마자
  Supabase 의 `reports` 를 직접 확인해, 오늘 리포트가 이미 있으면 수집·LLM·메일을 모두
  건너뛰고 끝냅니다 — 2026-12-29 에 429 로 가드가 재실행해 메일이 네 통 나간 일의 재발 방지입니다.
  로컬 실행과 `force` 입력은 이 DB 가드를 타지 않습니다.
- **수동 실행**: Actions 탭 → `daily-pipeline` → *Run workflow*. 오늘 리포트를 **일부러 다시
  만들려면** `force` 체크박스를 켜세요 — 가드를 건너뜁니다. 끄고 돌리면 이미 리포트가 있는
  날은 가드에서 멈춥니다.
- **중복 방지**: `concurrency` 로 스케줄/외부/수동이 겹쳐도 동시에 두 번 돌지 않음(멱등 안전).

리포트는 **오늘 날짜로 찍히되 내용은 직전 세션 마감 + 밤사이 뉴스**입니다(프리마켓
브리핑). 아침엔 당일 장이 아직 열리지 않았기 때문입니다. 다루는 구간은 실행 시각이
아니라 `pipeline.py` 의 `BRIEFING_CUTOFF_HOUR`(07:00 KST)로 자르므로, cron 이 밀려도
같은 구간을 다룹니다.

#### 아침 브리핑 메일 (선택)

파이프라인이 리포트를 저장한 뒤 내 Gmail 로 요약 메일을 보냅니다(07:15 KST 전후, 보내는
사람 = 받는 사람). 내 보유 종목의 감정·시그널(+근거 헤드라인 2개)과 전체 시그널 목록,
대시보드 링크가 들어갑니다. 본문은 LLM 리포트가 아니라 시그널·집계 행에서 결정론적으로
만듭니다.

1. Google 계정에서 **2단계 인증**을 켭니다.
2. https://myaccount.google.com/apppasswords 에서 **앱 비밀번호**(16자리)를 발급합니다.
   Gmail 비밀번호가 아니라 메일 보내기 전용이고, 같은 페이지에서 언제든 지울 수 있습니다.
3. GitHub repo **Settings → Secrets and variables → Actions** 에 등록합니다.
   - `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` (띄어쓰기 포함해 붙여 넣어도 됩니다)
   - `HOLDING_SYMBOLS` (선택): 보유 종목 코드만 콤마로, 예 `005930,000660`. 공개 레포라
     시크릿에 둡니다. 수량·평단은 넣지 않습니다.
     목표가·손절가를 함께 적으면 메일 맨 위에 **도달·근접(3% 이내)** 블록이 붙고, 도달한 날은
     제목 앞에 `[목표가 도달]` / `[손절가 도달]`이 붙습니다:
     `005930:stop=170000:target=250000,TSLA,PLTR:target=200` (국내 원, 해외 달러).
     대시보드 내 자산 → 목표가·손절가 → **메일 알림 설정 복사**가 이 줄을 만들어 줍니다.
     현재가는 서빙 API `/api/quotes` 로 받습니다(기본 `https://briefing-6pzj.onrender.com`,
     `BRIEFING_API_BASE` 로 변경). 시세를 못 받아도 메일은 가고 그 사실만 적힙니다.
4. 확인: 로컬 `.env` 에 같은 값을 넣고 `cd pipeline && python pipeline.py --notify-only`
   — 이미 저장된 오늘 데이터로 메일만 보냅니다(LLM 호출 없음).

시크릿이 없으면 알림 단계만 건너뜁니다. 전송이 실패해도 잡은 실패로 만들지 않고 경고만
남깁니다(리포트는 이미 저장됐으므로).

**예비 cron 으로 돈 날은 제목이 `⚠️ [지연]` 으로 시작하고** 본문 맨 위에 경고가 붙습니다.
아침 외부 스케줄러 호출이 없었거나 그 실행이 실패했다는 뜻이니 cron-job.org 실행 기록을
확인하세요. 2026-10-30 이후 외부 호출이 끊겼는데(토큰 만료 추정) 메일은 저녁에 계속 와서
3주간 아무도 몰랐던 일 때문에 넣었습니다. 중복 실행 가드 덕분에 하루 한 번만 갑니다 — `force`
로 다시 돌리면 다시 갑니다.

#### 왜 외부 스케줄러인가

GitHub 의 `schedule` 이벤트는 이 레포에서 **실측 중앙값 5시간 18분**(최소 38분, 최대
12.2시간) 밀립니다. 07:00 KST 에 예약해도 정오에 도는 일이 생겨 아침 리포트의
트리거로 쓸 수 없습니다. 그래서 정시성이 필요한 호출만 밖으로 뺍니다.

cron-job.org · UptimeRobot 등 무료 스케줄러에서 평일 07:00 KST 에 아래를 호출하세요.
**하루 한 번만** 발화하게 두세요(cron 표기로는 `0 7 * * 1-5`). 분 필드를 `*/15` 처럼
남기면 07:00/07:15/07:30/07:45 로 네 번 찔러 같은 구간 리포트를 세 번 덮어씁니다 —
2026-10-05~08 에 실제로 그랬습니다. 지금은 가드가 2·3·4 번째를 멈추지만, 발화 자체를
한 번으로 두는 것이 맞습니다.

```bash
curl -X POST \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer $GH_PAT" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  https://api.github.com/repos/sanngrok/briefing/actions/workflows/pipeline.yml/dispatches \
  -d '{"ref":"main"}'
```

`GH_PAT` 은 fine-grained personal access token 이며, 이 레포에 대한
**Actions: Read and write** 권한만 있으면 됩니다(다른 권한은 주지 마세요).
성공하면 HTTP 204 가 돌아오고 본문은 비어 있습니다.

**필요한 repo Secrets** (Settings → Secrets and variables → Actions):
`SUPABASE_URL`, `SUPABASE_KEY`(service_role), `GEMINI_API_KEY`,
`NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`.

> Secrets 등록 전에는 스케줄이 돌아도 파이프라인이 키 없음으로 실패합니다(정상).
> 등록 후 *Run workflow* 로 1회 수동 실행해 Supabase 적재를 확인하세요.

### API 배포 트리거 (deploy-render.yml)

Render 의 GitHub 연동이 이벤트를 못 받는 일이 반복돼(Events 탭에 아무것도 안 찍힘,
Auto-Deploy 는 `On Commit` 인데도 배포가 안 걸림), 배포를 GitHub Actions 에서 직접
찌릅니다. Deploy Hook 은 호출만 하면 배포가 시작되는 비밀 URL 이라 연동 상태와
무관하게 동작합니다.

```bash
# Render → 서비스 → Settings → Deploy Hook 에서 URL 복사 후
gh secret set RENDER_DEPLOY_HOOK      # 프롬프트에 붙여넣기 (화면에 안 찍힘)
```

- `api/**` 나 `runtime.txt` 가 바뀐 `main` push 에만 돕니다. 프론트 전용 커밋은
  Vercel 이 알아서 하므로 불필요한 배포가 가지 않습니다.
- Actions 탭 → `deploy-render` → *Run workflow* 로 수동 배포도 됩니다.
- 시크릿이 없으면 무엇을 등록해야 하는지 안내하고 실패합니다. URL 은 로그에
  출력되지 않습니다.

---

## 개발 로드맵 (마일스톤)

| # | 내용 | 상태 |
|---|---|---|
| M0 | 프로젝트 스캐폴딩 & 시크릿 골격 | ✅ |
| M1 | 스키마 적용 & 워치리스트 시드 | ✅ |
| M2 | 시세 슬라이스 (pykrx 검증) | ✅ |
| M3 | 뉴스 + 감정 슬라이스 | ✅ |
| M4 | 집계 & 시그널 + 단위테스트 | ✅ |
| M5 | 리포트 (그라운딩) | ✅ |
| M6 | FastAPI 서빙 레이어 | ✅ |
| M7 | 프론트엔드 (Recharts) | ✅ |
| M8 | GitHub Actions 워크플로우 | ✅ |
| M9 | 배포 (Render + Vercel) | ✅ |
| M10 | 내 포트폴리오 (보유·손익 관리) | ✅ |
| M11 | 토스증권 Open API 연동 (로컬 동기화) | ✅ |
| M12 | 보유 종목 워치리스트 자동 반영 | ✅ |

---

## 시그널 정의 (뉴스 감정 급변)

- 종목별 그날 뉴스 **평균 감정(-1~1)** 계산.
- **기준선** = 직전 `BASELINE_DAYS`(기본 5)일 평균 감정.
- 그날 기사 수 ≥ `MIN_NEWS`(기본 3) **AND** |오늘 - 기준선| ≥ `THRESHOLD`(기본 0.25) → 시그널 발화.
- 방향: delta>0 → `sentiment_surge_pos`, delta<0 → `sentiment_surge_neg`.
- 심각도: |delta| ≥`SEVERITY_HIGH`(0.50) `high`, ≥`SEVERITY_MID`(0.35) `mid`, 그 외 `low`.

> 감정 점수는 프롬프트의 **기준표**(`SENTIMENT_SCALE`)로 매깁니다 — 사건 유형을 눈금에
> 묶어 주지 않으면 모델이 0.8/0.5 몇 개 값으로 몰려 점수가 사실상 이진값이 됩니다.
> 임계치는 그 눈금 폭에 맞춰 환산한 값입니다(PROGRESS §8-H).
