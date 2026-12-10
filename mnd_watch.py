#!/usr/bin/env python3
"""
국방컨벤션 웨딩 잔여타임 감시기 (저부하·예의 준수 버전)

기본 동작: 2027년 6~12월 '토·일요일' 14:30 슬롯이 '예약완료' → '예약가능'으로 바뀌면 폰 알림

사이트 부담 최소화 원칙
  1. 한 번에 한 페이지만 요청 (7개월을 몰아서 조회하지 않고 순서대로 한 달씩 순환)
  2. 요청 간 최소 60초 간격 강제 (설정값과 무관하게 하한선 고정)
  3. 기본 10분에 7개월 전체를 한 바퀴 → 주간 시간 약 42회/시간 (사람이 가끔 새로고침하는 수준)
  4. 야간(00~07시)에는 3배 느리게
  5. 서버 오류·과부하(429/5xx) 응답 시 지수 백오프 (최대 30분), Retry-After 헤더 준수
  6. 403(접근 거부) 응답 시 우회하지 않고 즉시 중단 + 알림
  7. 시작 시 robots.txt 확인, 차단 경로면 실행하지 않음
  8. 고정된 일반 브라우저 헤더 1종만 사용 (UA 변조·IP 우회·프록시 등 회피 기법 없음)

사용 예:
  python mnd_watch.py                          # 기본 (10분 주기, 토·일, 14:30, 2027.6~12)
  python mnd_watch.py --sweep 15               # 더 느리게 (15분에 한 바퀴)
  python mnd_watch.py --weekdays 토            # 토요일만
  python mnd_watch.py --months 2027-6~2027-9   # 범위 변경
  python mnd_watch.py --once                   # 1회 전체 확인 (GitHub Actions용)
  python mnd_watch.py --test-notify            # 폰 알림 테스트

알림 채널 (환경변수):
  NTFY_TOPIC                         ntfy.sh 토픽 (폰에 ntfy 앱 설치 후 구독)
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID   텔레그램 봇
"""
import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime
from pathlib import Path

SITE = "https://www.mndconvention.co.kr"
BASE_URL = SITE + "/kor/reservation/schedule.php?year={y}&month={m}"
HEADERS = {  # 고정값 1종. 회전·위장하지 않음
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "ko-KR,ko;q=0.9",
}
MIN_GAP = 60          # 요청 간 최소 간격(초) — 하드 하한
MAX_BACKOFF = 1800    # 오류 시 최대 대기(초)
NIGHT = (0, 7)        # 야간 감속 시간대
NIGHT_FACTOR = 3

DAY_RE = re.compile(r"<time>\s*(\d{1,2})\s*</time>\s*<ul>\s*<li>\s*<em>(.*?)</em>", re.S)
SPAN_RE = re.compile(r"<span[^>]*>(.*?)</span>", re.S)
SLOT_RE = re.compile(r"(\d{1,2}:\d{2})\s*(.*)")
WEEKDAY = "월화수목금토일"


class Blocked(Exception):
    """403 등 사이트가 접근을 거부함 → 우회하지 않고 중단"""


class Throttled(Exception):
    def __init__(self, msg, retry_after=None):
        super().__init__(msg)
        self.retry_after = retry_after


def log(msg, err=False):
    print(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}", file=sys.stderr if err else sys.stdout, flush=True)


# ───────────────────────── 파싱 ─────────────────────────
def parse_schedule(html):
    result = {}
    for m in DAY_RE.finditer(html):
        slots = []
        for raw in SPAN_RE.findall(m.group(2)):
            text = re.sub(r"<[^>]+>", "", raw).replace("&nbsp;", " ").strip()
            sm = SLOT_RE.match(text)
            if sm:
                slots.append((sm.group(1), sm.group(2).strip()))
        result[int(m.group(1))] = slots
    return result


def is_available(status):
    return "가능" in status  # '예약가능', '예약가능(할인)'. '예약불가'·'예약완료' 제외


def find_open(year, month, html, target_time, dates=None, weekdays=None):
    sched = parse_schedule(html)
    if not sched:
        raise ValueError("달력 구조를 찾지 못함 (사이트 구조 변경 가능성)")
    found = []
    for day, slots in sorted(sched.items()):
        if dates and day not in dates:
            continue
        wd = WEEKDAY[datetime(year, month, day).weekday()]
        if weekdays and wd not in weekdays:
            continue
        for t, status in slots:
            if t == target_time and is_available(status):
                found.append({"key": f"{year}-{month:02d}-{day:02d} {t}",
                              "label": f"{year}.{month}.{day}({wd}) {t} {status}",
                              "url": BASE_URL.format(y=year, m=month)})
    return found


# ───────────────────────── 네트워크 ─────────────────────────
def robots_allowed():
    rp = urllib.robotparser.RobotFileParser()
    try:
        req = urllib.request.Request(SITE + "/robots.txt", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15) as r:
            rp.parse(r.read().decode("utf-8", "replace").splitlines())
    except Exception as e:
        log(f"robots.txt 확인 불가({e}) → 기본 허용으로 진행")
        return True
    return rp.can_fetch(HEADERS["User-Agent"], BASE_URL.format(y=2027, m=6))


def fetch(year, month):
    req = urllib.request.Request(BASE_URL.format(y=year, m=month), headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Blocked(f"HTTP {e.code} 접근 거부")
        if e.code == 429 or e.code >= 500:
            ra = e.headers.get("Retry-After")
            raise Throttled(f"HTTP {e.code}", int(ra) if ra and ra.isdigit() else None)
        raise


def notify(title, body, url=None, urgent=True):
    print(f"\a", end="")
    log(f"🔔 {title} | {body.replace(chr(10), ' / ')}")
    sent = False
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            h = {"Title": title.encode("utf-8"), "Priority": "urgent" if urgent else "default",
                 "Tags": "bell"}
            if url:
                h["Click"] = url
            urllib.request.urlopen(urllib.request.Request(
                f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), headers=h, method="POST"),
                timeout=10).read()
            sent = True
        except Exception as e:
            log(f"ntfy 전송 실패: {e}", err=True)
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            text = f"🔔 {title}\n{body}" + (f"\n{url}" if url else "")
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                                   data=urllib.parse.urlencode({"chat_id": chat, "text": text}).encode(),
                                   timeout=10).read()
            sent = True
        except Exception as e:
            log(f"텔레그램 전송 실패: {e}", err=True)
    if not (topic or (token and chat)):
        log("(폰 알림 미설정: NTFY_TOPIC 또는 TELEGRAM_* 환경변수를 설정하세요)")
    return sent


# ───────────────────────── 설정 ─────────────────────────
def parse_months(values):
    out = []
    for v in values:
        if "~" in v:
            a, b = v.split("~")
            y, m = map(int, a.split("-"))
            y2, m2 = map(int, b.split("-"))
            while (y, m) <= (y2, m2):
                out.append((y, m))
                y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        else:
            y, m = v.split("-")
            out.append((int(y), int(m)))
    return out


def next_gap(base):
    gap = base * random.uniform(0.8, 1.2)
    if NIGHT[0] <= datetime.now().hour < NIGHT[1]:
        gap *= NIGHT_FACTOR
    return max(MIN_GAP, gap)


def main():
    ap = argparse.ArgumentParser(description="국방컨벤션 잔여타임 감시 (저부하)")
    ap.add_argument("--months", nargs="+", default=["2027-6~2027-12"],
                    help="감시할 달 (예: 2027-6 또는 2027-6~2027-12)")
    ap.add_argument("--time", default="14:30", help="감시할 시간 (기본 14:30)")
    ap.add_argument("--weekdays", default="토일", help="감시 요일 (기본 '토일', 'all'=전체)")
    ap.add_argument("--dates", nargs="*", type=int, help="특정 날짜만 (예: 5 6 12)")
    ap.add_argument("--sweep", type=float, default=10,
                    help="전체 달을 한 바퀴 도는 주기(분). 요청 간격은 최소 60초로 고정")
    ap.add_argument("--remind", type=int, default=15, help="열린 상태 지속 시 재알림 간격(분)")
    ap.add_argument("--once", action="store_true", help="전체 1회 확인 후 종료")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--state", default=str(Path(__file__).with_name("mnd_state.json")))
    a = ap.parse_args()

    months = parse_months(a.months)
    hh, mm = a.time.split(":")
    target = f"{int(hh):02d}:{mm}"
    dates = set(a.dates) if a.dates else None
    weekdays = None if a.weekdays.lower() == "all" else set(a.weekdays)
    desc = (f"{months[0][0]}.{months[0][1]}~{months[-1][0]}.{months[-1][1]}"
            if len(months) > 1 else f"{months[0][0]}.{months[0][1]}")
    if weekdays:
        desc += f" {''.join(w for w in WEEKDAY if w in weekdays)}요일"
    desc += f" {target}"

    if a.test_notify:
        sys.exit(0 if notify("국방컨벤션 감시 테스트", f"{desc} 감시 알림 테스트입니다.") else 1)

    if not robots_allowed():
        log("robots.txt가 이 페이지 수집을 금지하고 있어 실행하지 않습니다.", err=True)
        sys.exit(2)

    # ── 1회 모드 (GitHub Actions) ──
    if a.once:
        opens = []
        for i, (y, m) in enumerate(months):
            if i:
                time.sleep(random.uniform(5, 8))
            try:
                opens += find_open(y, m, fetch(y, m), target, dates, weekdays)
            except Blocked as e:
                log(f"{e} → 중단 (우회하지 않음)", err=True)
                sys.exit(3)
        if opens:
            notify(f"국방컨벤션 {target} 자리 났어요!",
                   "\n".join(o["label"] for o in opens), opens[0]["url"])
        else:
            log(f"{desc} 잔여 없음")
        return

    # ── 상시 감시 모드: 한 번에 한 달씩 순환 ──
    base_gap = max(MIN_GAP, a.sweep * 60 / len(months))
    state_path = Path(a.state)
    try:
        last_alert = json.loads(state_path.read_text(encoding="utf-8")).get("last_alert", {})
    except Exception:
        last_alert = {}
    open_now = {}        # key -> item (전체 달 기준 현재 열린 슬롯)
    backoff, fails, fail_alerted = 0, 0, False
    per_hour = 3600 / base_gap

    log(f"▶ 감시 시작: {desc} | {len(months)}개월 순환, 요청 간격 약 {base_gap:.0f}초 "
        f"(주간 ~{per_hour:.0f}회/시간, 야간 1/{NIGHT_FACTOR})")
    idx = 0
    while True:
        y, m = months[idx]
        prefix = f"{y}-{m:02d}-"
        try:
            found = find_open(y, m, fetch(y, m), target, dates, weekdays)
            if fail_alerted:
                notify("감시 복구됨", "사이트 확인이 다시 정상입니다.", urgent=False)
            backoff, fails, fail_alerted = 0, 0, False

            # 이번 달 결과로 갱신
            for k in [k for k in open_now if k.startswith(prefix)]:
                if k not in {f["key"] for f in found}:
                    log(f"{k} 다시 마감됨")
                    open_now.pop(k)
                    last_alert.pop(k, None)
            for f in found:
                open_now[f["key"]] = f

            now = time.time()
            due = [f for f in found if now - last_alert.get(f["key"], 0) >= a.remind * 60]
            if due:
                is_new = any(f["key"] not in last_alert for f in due)
                notify(f"🚨 국방컨벤션 {target} 자리 났어요!" if is_new
                       else f"국방컨벤션 {target} 아직 비어있어요 (재알림)",
                       "\n".join(o["label"] for o in open_now.values())
                       + "\n→ 바로 예약상담(카톡/전화) 하세요", due[0]["url"])
                for f in due:
                    last_alert[f["key"]] = now
            state_path.write_text(json.dumps({"last_alert": last_alert}, ensure_ascii=False),
                                  encoding="utf-8")
            log(f"{y}.{m} 확인 — " + (f"열림 {len(found)}건" if found else "잔여 없음"))
            idx = (idx + 1) % len(months)
            wait = next_gap(base_gap)

        except Blocked as e:
            log(f"{e} → 우회하지 않고 감시를 중단합니다.", err=True)
            notify("⛔ 감시 중단", f"사이트가 접근을 거부했어요({e}). 우회하지 않고 멈췄어요.",
                   urgent=False)
            sys.exit(3)
        except Exception as e:
            fails += 1
            retry_after = getattr(e, "retry_after", None)
            backoff = min(MAX_BACKOFF, max(base_gap, backoff * 2 if backoff else base_gap * 2))
            wait = max(backoff, retry_after or 0)
            log(f"확인 실패({fails}): {e} → {wait/60:.1f}분 후 재시도", err=True)
            if fails >= 5 and not fail_alerted:
                notify("⚠ 감시 지연", f"사이트 확인이 {fails}회 연속 실패했어요: {e}",
                       urgent=False)
                fail_alerted = True
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n감시 종료")
