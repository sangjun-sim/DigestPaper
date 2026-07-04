# arXiv cond-mat Digest — Code Review (Claude Opus 4.8)

> 리뷰어: Claude Opus 4.8 | 일시: 2026-06-26

전반적으로 잘 구조화되어 있고 환경변수 기반 설정, 재시도, 상태 관리, 멀티파트 이메일 구성 등 실무적 디테일이 잘 잡혀 있습니다. 다만 아래 항목들을 개선하면 견고성과 정확성이 크게 올라갑니다.

---

## 1. 버그 / 잠재적 문제

### 🔴 (중요) 다운로드한 이미지의 content-type 검증 누락 — `enrich.py`
`download_images` 단계에서 `ir.raise_for_status()`만 하고 응답이 실제 이미지인지 확인하지 않습니다.
```python
fig["data"] = ir.content
fig["content_type"] = ir.headers.get("Content-Type", "image/png")
```
- 서버가 200으로 HTML 에러 페이지를 반환하면 `text/html` 데이터가 그대로 이미지로 저장됩니다.
- `build_message`에서 `subtype = ctype.split("/")[1]` → `subtype="html"`이 되어 `MIMEImage`가 깨지거나 메일 클라이언트에서 렌더 실패합니다.

**조치:** `if not ir.headers.get("Content-Type","").startswith("image/"): continue`로 비-이미지 응답을 건너뛰세요.

### 🔴 (중요) 날짜 윈도우와 arXiv 발표 스케줄의 불일치
`submittedDate:[target_date 00:00 ~ 익일 00:00-1분]`(로컬→UTC)로 필터링하지만, arXiv의 "new" 공지는 제출일과 발표일이 다릅니다(미국 동부 14:00 마감, 공지는 다음 영업일).
- 특정 날짜에 논문이 0건이거나 의도와 다른 집합이 잡힐 수 있습니다.

**조치:** 목적이 "오늘 발표분"이면 발표 윈도우(전일 14:00 ET 기준)로 보정 권장. 최소한 README/주석에 "submittedDate 기준"임을 명확히 하세요.

### 🟡 `announce_type` 신뢰성
`parse_entry`에서 `arxiv_announce_type`가 없으면 `summary_raw`에서 정규식으로 추출하거나 `"new"`로 기본값을 설정합니다. 그러나 `summary_raw`가 비거나 패턴이 맞지 않으면 실제 `replace` 논문이 `"new"`로 잘못 분류될 수 있습니다.

### 🟡 모듈 레벨 `EMAIL_TO` 평가
`EMAIL_TO = os.environ.get("EMAIL_TO", GMAIL_ADDRESS)` — import 시점에 평가되어 `GMAIL_ADDRESS`가 비면 함께 빈 값이 됩니다. `main()` 진입 시 설정 검증 함수로 모으는 것을 권장.

### 🟡 페이지네이션 부재
`fetch_entries`는 `total > len(entries)`일 때 경고만 하고 첫 페이지만 사용합니다. `start` 증가 루프 추가 필요.

### 🟡 요약 실패 처리 미흡
`summarize_paper`는 `{"error": True}`를 반환하지만 `main`에서 이를 확인하지 않습니다. 빈 요약 논문이 조용히 메일에 포함됩니다.

---

## 2. 에러 핸들링 공백

### `fetch_entries` 네트워크 실패가 무음 처리됨
`feedparser.parse`는 네트워크 오류를 예외가 아닌 `feed.bozo`로 흡수합니다. arXiv 다운/타임아웃 시 `entries=[]`가 되어 "오늘 새 논문 없음"으로 잘못 결론날 수 있습니다.

**조치:** `bozo`이면서 `entries`가 비고 `status`가 비정상일 때는 경고가 아닌 명시적 실패/재시도. `feedparser.parse(url, request_headers=HEADERS)`로 User-Agent도 지정 권장.

### `requests` 호출 전반에 재시도/백오프 없음
`_call_ollama`, `_call_anthropic`, `enrich._get` 모두 일시적 5xx/타임아웃에 단발성.

**조치:** `requests.Session` + `urllib3.Retry` 도입 권장.

### `r.json()["message"]["content"]` (`_call_ollama`)
응답 형식이 어긋나면 `KeyError`로 죽습니다. `summarize_paper`의 `try/except`가 잡아주긴 하나, 의미 있는 로그를 위해 직접 가드 권장.

### `save_state` 디스크 쓰기 실패 미처리
권한/디스크 문제 시 예외로 종료. `try/except`로 경고 후 진행 여부를 결정하세요.

---

## 3. 성능 / 효율

### 완전 직렬 처리
논문마다 `summarize_paper`(LLM) → `enrich_paper`(HTTP 다수 + sleep)가 순차 실행됩니다. 수십~수백 편이면 매우 느립니다.

**조치:** `enrich`(I/O 바운드)는 `ThreadPoolExecutor`로 병렬화하되 동시성을 2~3으로 제한. LLM은 Ollama 단일 인스턴스면 직렬 유지.

### 이미지 크기 상한 없음
원본 figure가 수 MB일 수 있고, 임베딩 누적 시 Gmail 25MB 한도 초과로 발송 실패 가능.

**조치:** 다운로드 시 `Content-Length`/실제 바이트 상한과 전체 합산 상한을 두세요.

### `enrich._get` 이미지에 `stream` 미사용
큰 파일을 메모리에 통째 적재. `stream=True` + 청크 누적 권장.

---

## 4. 기타 관찰

- **`enrich.py`의 `"<html" in r.text[:2000]` 검사** — arxiv.org/html은 "HTML 미제공" 안내 페이지도 200 + `<html>`을 반환할 수 있어 통과합니다. `figs/eqs`가 비면 다음 소스로 넘어가므로 실질 피해는 작지만, 명시적 "not available" 마커 검사를 추가하면 정확해집니다.
- **`_date_bounds_utc`의 "익일 00:00 − 1분"** — 분 단위(`%Y%m%d%H%M`) 경계라 23:59 제출 논문이 경계 처리에서 누락될 미세 가능성. 끝 경계를 익일 00:00으로 두고 반열림 구간으로 처리하는 편이 깔끔합니다.
- **민감정보 처리 양호** — 앱 비밀번호를 로그에 남기지 않고 `SMTP_SSL` 사용.
- **상태 저장 순서 설계 양호** — `send_message` 성공 후 `save_state` 호출이라, 발송 실패 시 상태 미저장 → 다음 실행 재처리되는 안전한 흐름.

---

## 우선순위 요약

| # | 항목 | 파일 | 심각도 |
|---|------|------|--------|
| 1 | 이미지 content-type 검증 (깨진 임베딩 방지) | `enrich.py` | 🔴 |
| 2 | fetch 네트워크 실패 무음 처리 보완 | `arxiv_digest.py` | 🔴 |
| 3 | 이미지 크기 상한 (Gmail 25MB 초과 방지) | `enrich.py` | 🟡 |
| 4 | 요약 실패(`error`) 처리 정책 명확화 | `arxiv_digest.py` | 🟡 |
| 5 | `requests` 재시도/백오프 추가 | 양쪽 | 🟡 |
| 6 | enrich I/O 병렬화 | `arxiv_digest.py` | 🟢 |
