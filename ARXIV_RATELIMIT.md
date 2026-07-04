# arXiv API Rate-Limit 원인 및 방지 방법

> Claude Opus 답변 — 2026-07-02

---

## 증상

`feedparser`가 `<unknown>:2:0: syntax error`를 반환하고 0 entries. XML이 아닌 응답(HTML 에러페이지 또는 `Rate exceeded.` 같은 평문)이 반환된 것으로, feedparser가 2번째 줄에서 파싱 실패한 것.

---

## 질문 1: 왜 발생하는가?

### 트리거 조건

- **명시적 정책**: arXiv TOU는 "한 번에 하나의 연결, 요청 사이 최소 3초 간격" 요구. 3.1초 딜레이는 기준선에 아슬아슬하게 걸침.
- **동시성/버스트 감지**: 요청 간격뿐 아니라 소스 IP 단위 단기 요청 밀도도 감지. 직전 실행 후 20분 뒤 재실행은 "하루 1회" 설계 의도를 벗어난 비정상 반복 패턴으로 IP가 일시 throttle 목록에 오를 수 있음.
- **인프라 계층 차단**: 실제 차단의 상당수는 arXiv 애플리케이션이 아니라 앞단 **CDN/로드밸런서(Fastly 등)**가 429/503 또는 HTML 챌린지 페이지를 반환하며 발생. 이 응답은 XML이 아니므로 feedparser가 즉시 syntax error.
- **User-Agent 부재**: 기본 Python-urllib/빈 UA는 봇으로 분류돼 우선 차단 대상이 되기 쉬움.
- **API 자체 flakiness**: 잘 알려진 이슈로, 정상 요청도 간헐적으로 빈 응답/에러를 반환함 (arxiv.py #129 등). 항상 내 잘못만은 아님.

### 결론

3.1초는 규정 하한에 근접했지만 여유가 없고, 20분 뒤 재실행이 겹치면서 IP 단기 밀도 초과 → CDN이 non-XML 응답 반환 → feedparser 파싱 실패. 가장 유력한 시나리오.

---

## 질문 2: 방지 방법

### A. 응답 검증 — 최우선

지금 코드는 뭐가 왔는지 확인 없이 feedparser에 바로 넘김. `requests`로 먼저 받아서 검사:

```python
import requests, time, feedparser

HEADERS = {"User-Agent": "my-daily-digest/1.0 (mailto:you@example.com)"}

def fetch_with_retry(url, params, max_retries=3):
    for attempt in range(max_retries):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=30)
            if r.status_code == 200 and "xml" in r.headers.get("Content-Type", ""):
                return feedparser.parse(r.text)
            else:
                wait = (2 ** attempt) * 10  # 지수 백오프: 10s, 20s, 40s
                time.sleep(wait)
        except Exception as e:
            time.sleep(10)
    return None  # 실패 처리
```

지금은 조용히 0 entries로 넘어가 **데이터 유실이 발생하는 게 진짜 문제**.

### B. 딜레이 증가 + 지터(jitter)

```python
import random
time.sleep(4.0 + random.uniform(0, 1.5))  # 4~5.5초
```

### C. 지수 백오프 재시도

위 예시 코드 참고. 10s → 20s → 40s.

### D. 식별 가능한 User-Agent

```
User-Agent: my-daily-digest/1.0 (mailto:you@example.com)
```

arXiv는 식별 가능한 클라이언트를 선호하며 차단 우선순위에서 밀려남.

### E. 중복 실행 방지 (운영)

20분 뒤 재실행이 이번 사고의 방아쇠. lockfile 또는 마지막 성공 실행 timestamp로 가드:

```python
# 예: 최근 6시간 내 성공했으면 skip
if last_success_within(hours=6):
    sys.exit(0)
```

### F. 차단됐을 때 회복

한 번 throttle되면 즉시 재시도 말고 수 분~수십 분 쿨다운 후 재개. 20분 간격 반복이 오히려 차단을 연장시킬 수 있음.

### G. (선택) 더 안정적인 소스

신규 논문 카테고리별 수집이 목적이면 **arXiv RSS 피드**(`http://rss.arxiv.org/rss/<category>`)가 rate-limit에 덜 민감하고 일일 업데이트 용도에 적합. 대량/정기 수집은 OAI-PMH나 Kaggle/S3 bulk data가 정석.

---

## 우선순위 요약

| 순위 | 항목 |
|------|------|
| ① | 응답 Content-Type/status 검증 후 파싱 (무음 실패 제거) |
| ② | 딜레이 4~5초 + 지터 |
| ③ | 지수 백오프 재시도 |
| ④ | 식별 가능한 User-Agent |
| ⑤ | 중복 실행 락 (최근 6시간 내 성공 시 skip) |

이 다섯 가지면 이번 증상은 거의 재발하지 않음.
