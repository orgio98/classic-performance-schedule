"""
공연장 공식 일정 보완 수집기

1) 롯데콘서트홀
   - 연간일정 페이지(https://www.lotteconcerthall.com/product/ko/performance/year)는
     목록을 화면에 그리기 전 JSON("Schedule": [...])으로 HTML 안에 담아 보낸다.
     올해 일정은 이 JSON을 그대로 읽고, 다음 해 일정은 페이지가 쓰는 검색 API
     (/api/historyBack/create → /product/performance/year/search?q=)로 받는다.
   - 롯데 공식 일정을 못 받았을 때만 서울시향 공식 일정으로 보완한다.

2) 예술의전당
   - 연간일정 페이지가 쓰는 /site/main/program/schedule_year_ajax 를 직접 호출한다.
     (CATEGORY_PRIMARY=2 음악당, 3 오페라하우스. 전시장은 제외)
   - 음악당 공연은 클래식으로 보고, 오페라하우스 공연은 오페라/발레/무용 키워드가
     있는 것만 남긴다.

3) 세종문화회관
   - 공연 목록 페이지가 쓰는 performListData.do(리스트형)를 기간을 넓혀 호출한다.
     세종문화회관이 붙인 장르(클래식/오페라/무용/합창)를 그대로 쓴다.
     (사이트가 조회 기간을 1년으로 제한하므로 최대 1년 앞까지)

4) 고양아람누리
   - 공식 공연목록 https://www.artgy.or.kr/PF/PF0201L.aspx
   - 목록 자체의 텍스트를 읽어 아람누리만 추출한다.
   - 상세 페이지를 전부 순회하는 방식은 사용하지 않는다.

공식 사이트 접근 실패 시 기존 venue_schedules.json의 해당 공연장 데이터는 보존한다.
"""

import html
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta, datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin
from urllib.request import Request, urlopen

OUT = Path("data/venue_schedules.json")
KOPIS_JSON = Path("data/performances.json")
ORGANIZER_TYPE = "venue_schedule_official_organizer"
LOOKAHEAD_DAYS = 400  # 연간 일정이므로 다음 해 일정까지 넉넉히
TIMEOUT = 30

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/154.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}

LOTTE_BASE = "https://www.lotteconcerthall.com"
LOTTE_YEAR = LOTTE_BASE + "/product/ko/performance/year"
LOTTE_KEY_API = LOTTE_BASE + "/api/historyBack/create"
LOTTE_SEARCH_API = LOTTE_BASE + "/product/performance/year/search?q="
SAC_BASE = "https://www.sac.or.kr"
SAC_YEAR_AJAX = SAC_BASE + "/site/main/program/schedule_year_ajax"
SAC_YEAR_PAGE = SAC_BASE + "/site/main/program/schedule_year"
SEJONG_BASE = "https://www.sejongpac.or.kr"
SEJONG_LIST_PAGE = SEJONG_BASE + "/portal/performance/performance/performList.do?menuNo=200004"
SEJONG_LIST_AJAX = SEJONG_BASE + "/portal/performance/performance/performListData.do?viewType=CONTBODY"
GOYANG_LIST = "https://www.artgy.or.kr/PF/PF0201L.aspx"
SEOUL_PHIL_HOME = "https://www.seoulphil.or.kr/"
SEOUL_PHIL_SEASON = "https://www.seoulphil.or.kr/srvc/bbs/1/detail?dynmPstNo=1186"

# 서울시향 말러 4번(11/26·27, 롯데콘서트홀)의 실제 예매 페이지 (NOL 티켓)
MAHLER4_TICKET = "https://nol.yanolja.com/ticket/products/25013766"

IGNORE_LINES = {
    "상세", "상세 예매", "예매", "찜", "Image", "이미지",
    "진행", "예정", "종료", "공연정보", "더보기", "자세히 보기",
}


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip()


def norm_title(s):
    return re.sub(r"[^0-9A-Za-z가-힣]", "", s or "").lower()


def norm_date(s):
    """날짜 문자열(2026-10-16, 2026.10.16, 20261016 등)을 YYYYMMDD로 정규화. 실패 시 ''."""
    if not s:
        return ""
    digits = re.sub(r"\D", "", str(s))
    return digits[:8] if len(digits) >= 8 else ""


def fetch(url, jina=True):
    errors = []

    try:
        req = Request(url, headers=HEADERS)
        with urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read()
            charset = r.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, "ignore")
    except Exception as e:
        errors.append(f"urllib:{e}")

    try:
        cp = subprocess.run(
            [
                "curl", "-L", "--http1.1", "--compressed",
                "--connect-timeout", "15", "--max-time", str(TIMEOUT),
                "-A", HEADERS["User-Agent"], "-sS", url,
            ],
            capture_output=True, text=True, encoding="utf-8",
            errors="ignore", timeout=TIMEOUT + 8,
        )
        if cp.returncode == 0 and len(cp.stdout.strip()) > 200:
            return cp.stdout
        errors.append(f"curl:{cp.returncode}")
    except Exception as e:
        errors.append(f"curl:{e}")

    if jina:
        # Jina Reader is only a transport fallback; the source URL remains
        # the official venue/organizer URL in the resulting record.
        proxy = "https://r.jina.ai/http://" + url.split("://", 1)[-1]
        try:
            cp = subprocess.run(
                [
                    "curl", "-L", "--connect-timeout", "15",
                    "--max-time", "45", "-sS", proxy,
                ],
                capture_output=True, text=True, encoding="utf-8",
                errors="ignore", timeout=55,
            )
            if cp.returncode == 0 and len(cp.stdout.strip()) > 200:
                return cp.stdout
            errors.append(f"jina:{cp.returncode}")
        except Exception as e:
            errors.append(f"jina:{e}")

    raise RuntimeError(" | ".join(errors))


def normalize_date_line(s):
    vals = []
    for m in re.finditer(
        r"(20\d{2})[.\-/년]\s*(\d{1,2})[.\-/월]\s*(\d{1,2})", s or ""
    ):
        try:
            vals.append(
                f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}"
            )
        except ValueError:
            pass
    return sorted(set(vals))


def overlap(start, end, lo, hi):
    return bool(start) and not ((end or start) < lo or start > hi)


def extract_time(text):
    m = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text or "")
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


NON_CLASSICAL_KEYS = (
    "뮤지컬", "연극", "트로트", "가요", "재즈", "힙합",
    "아이돌", "마술", "서커스", "인형극", "아동극", "어린이극", "토크", "강연",
    "전시", "영화", "국악", "판소리", "사물놀이", "코미디", "개그", "시낭송",
    "musical", "jazz", "trot",
)
CLASSICAL_KEYS = (
    "교향", "시향", "오케스트라", "필하모닉", "심포니", "관현악", "philharmonic",
    "orchestra", "symphony", "오페라", "opera", "합창", "칸타타", "choir", "choral",
    "발레", "무용", "댄스", "ballet", "dance",
    "피아노", "바이올린", "첼로", "비올라", "플루트", "클라리넷", "오보에", "바순",
    "호른", "트럼펫", "하프", "실내악", "독주", "리사이틀", "앙상블",
    "듀오", "트리오", "콰르텟", "퀄텟", "quartet", "recital", "chamber",
    "협주곡", "콘체르토", "클래식", "classic", "음악회", "아리아", "성악", "레퀴엠",
)


def genre(title):
    """클래식/무용 공연이면 화면용 장르, 아니면 None. (KOPIS 쪽 분류와 같은 이름 사용)"""
    t = (title or "").lower()
    if any(k in t for k in NON_CLASSICAL_KEYS):
        return None
    if any(k in t for k in ("발레", "무용", "댄스", "ballet", "dance")):
        return "발레·무용"
    if "오페라" in t or "opera" in t:
        return "오페라"
    if any(k in t for k in ("합창", "칸타타", "choral", "choir")):
        return "합창"
    if any(k in t for k in (
        "교향", "시향", "필하모닉", "오케스트라", "심포니", "관현악",
        "orchestra", "symphony", "philharmonic",
    )):
        return "오케스트라"
    if any(k in t for k in CLASSICAL_KEYS):
        return "실내악·독주"
    return None


def make_item(venue, title, start, end, source_url, raw="",
              source_type="venue_schedule", specific_dates=None):
    return {
        "id": f"{venue}:{start}:{norm_title(title)}",
        "venue": venue,
        "facility_name": venue,
        "name": title,
        "start_date": start,
        "end_date": end or start,
        "specific_dates": specific_dates or [],
        "time": extract_time(raw),
        "genre": genre(title),
        "genre_guessed": False,
        "source": venue,
        "source_type": source_type,
        "source_url": source_url,
        "booking_links": [{"name": venue, "url": source_url}],
        "is_kopis": False,
    }


def text_lines(text):
    text = re.sub(r"<[^>]+>", "\n", text)
    lines = []
    for x in text.splitlines():
        x = clean(x)
        if x:
            lines.append(x)
    return lines


def candidate_title(lines, idx):
    # The official Goyang/Lotte pages repeat title -> action/status -> date -> hall.
    # Search backward for the nearest meaningful title.
    for j in range(idx - 1, max(-1, idx - 10), -1):
        s = clean(lines[j])
        if not s or s in IGNORE_LINES:
            continue
        if re.fullmatch(r"(아람|어울림)\s*(예정|진행|종료)?", s):
            continue
        if re.fullmatch(r"20\d{2}[-./]\d{1,2}[-./]\d{1,2}.*", s):
            continue
        if len(s) < 3 or len(s) > 180:
            continue
        if s.startswith(("Home >", "Select", "Input", "공연 >")):
            continue
        return s
    return ""


def collect_goyang(lo, hi):
    items = {}
    success = 0

    for page in range(1, 9):
        url = GOYANG_LIST if page == 1 else f"{GOYANG_LIST}?page={page}"
        try:
            raw = fetch(url, jina=True)
        except Exception as e:
            print(f"[WARN] 고양 공식 목록 p{page} 실패: {e}", file=sys.stderr)
            continue

        success += 1
        lines = text_lines(raw)

        for i, line in enumerate(lines):
            dates = normalize_date_line(line)
            if not dates:
                continue

            start, end = dates[0], dates[-1]
            if not overlap(start, end, lo, hi):
                continue

            # Hall marker is normally immediately after the date.
            neighborhood = " ".join(lines[i:min(i + 4, len(lines))])
            if "아람" not in neighborhood:
                continue
            if "어울림" in neighborhood and "아람" not in neighborhood:
                continue

            title = candidate_title(lines, i)
            if not title:
                continue

            # Exclude package-only navigation entries when a real event title follows.
            if "패키지" in title and len(title) < 12:
                continue

            item = make_item(
                "고양아람누리",
                title,
                start,
                end,
                GOYANG_LIST,
                line,
                specific_dates=dates if len(dates) > 1 else [],
            )
            items[item["id"]] = item

    print(f"[고양아람누리] 공식 목록 성공 {success}페이지 / {len(items)}건")
    return list(items.values()), bool(success)


def http(url, data=None, accept_json=False, extra_headers=None):
    """GET/POST 요청. urllib 실패 시 curl로 한 번 더 시도한다 (Jina 경유 없음)."""
    headers = dict(HEADERS)
    headers.update(extra_headers or {})
    if accept_json:
        headers["Accept"] = "application/json, text/plain, */*"
        headers["X-Requested-With"] = "XMLHttpRequest"
    body = urlencode(data).encode() if data is not None else None
    errors = []
    try:
        req = Request(url, data=body, headers=headers)
        with urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read()
            return raw.decode(r.headers.get_content_charset() or "utf-8", "ignore")
    except Exception as e:
        errors.append(f"urllib:{e}")
    cmd = ["curl", "-L", "--http1.1", "--compressed", "--connect-timeout", "15",
           "--max-time", str(TIMEOUT), "-sS", "-A", HEADERS["User-Agent"]]
    if accept_json:
        cmd += ["-H", "Accept: application/json", "-H", "X-Requested-With: XMLHttpRequest"]
    for k, v in (extra_headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if data is not None:
        for k, v in data.items():
            cmd += ["--data-urlencode", f"{k}={v}"]
    cmd.append(url)
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                            errors="ignore", timeout=TIMEOUT + 8)
        if cp.returncode == 0 and cp.stdout.strip():
            return cp.stdout
        errors.append(f"curl:{cp.returncode}:{cp.stderr.strip()[:120]}")
    except Exception as e:
        errors.append(f"curl:{e}")
    raise RuntimeError(" | ".join(errors))


def abs_url(base, path):
    if not path:
        return ""
    if path.startswith("http"):
        return path
    return base + quote(path, safe="/%?=&.-_~")


def hall_label(venue, hall):
    """KOPIS와 같은 시설명 표기로 맞춘다 (화면의 홀 필터가 하나로 묶이도록)."""
    hall = clean(hall)
    if venue == "예술의전당":
        h = hall.replace("IBK기업은행챔버홀", "IBK챔버홀").replace(" ", "")
        h = {"CJ토월극장": "CJ 토월극장"}.get(h, h)
        return f"예술의전당 [서울] ({h})" if h else "예술의전당"
    if venue == "롯데콘서트홀":
        return f"롯데콘서트홀 ({hall or '롯데콘서트홀'})"
    if venue == "세종문화회관":
        return f"세종문화회관 ({hall})" if hall else "세종문화회관"
    return venue


def classify(title, venue_says_classical):
    """
    (장르, 확인여부) 반환. 클래식/무용이 아니면 (None, False).
    venue_says_classical: 공연장이 직접 '클래식'으로 분류했거나 음악당 공연인 경우.
    """
    if "공연취소" in (title or "").replace(" ", ""):
        return None, False
    g = genre(title)
    if g:
        return g, True
    t = (title or "").lower()
    if venue_says_classical and not any(k in t for k in NON_CLASSICAL_KEYS):
        return "실내악·독주", True
    return None, False


def lotte_period_dates(day):
    """Period '13, 15, 18' 처럼 같은 달 안의 여러 회차를 YYYYMMDD 목록으로."""
    begin = norm_date(day.get("PlayBeginDate"))
    end = norm_date(day.get("PlayEndDate")) or begin
    if not begin:
        return []
    ym = begin[:6]
    out = []
    for part in re.split(r"[,\s]+", str(day.get("Period") or "")):
        m = re.fullmatch(r"(\d{1,2})(?:[~\-](\d{1,2}))?", part)
        if not m:
            continue
        a = int(m.group(1))
        b = int(m.group(2) or a)
        for d in range(a, b + 1):
            out.append(f"{ym}{d:02d}")
    out = sorted({d for d in out if begin <= d <= end})
    return out or sorted({begin, end})


def lotte_schedule_from_html(raw):
    i = raw.find('"Schedule":')
    if i < 0:
        raise ValueError("연간일정 JSON(Schedule)을 찾지 못함")
    sched, _ = json.JSONDecoder().raw_decode(raw[i + len('"Schedule":'):])
    return sched


def lotte_schedule_for_year(year):
    filt = {"Year": year, "Categories": None, "Category": 1469,
            "ProductionTypeID": 0, "TheaterID": None, "SearchText": None}
    res = json.loads(http(LOTTE_KEY_API, {"value": json.dumps(filt)}, accept_json=True))
    if res.get("Code") != 0 or not res.get("Tag"):
        raise ValueError(f"검색 키 발급 실패: {res}")
    data = json.loads(http(LOTTE_SEARCH_API + res["Tag"], accept_json=True))
    return data.get("Schedule") or []


LOTTE_DROP_GENRES = {"대중음악", "뮤지컬", "재즈", "국악", "크로스오버", "행사", "마스터클래스", "뉴에이지"}


def collect_lotte_year(lo, hi):
    items = {}
    years = list(range(int(lo[:4]), int(hi[:4]) + 1))
    ok_years = 0
    this_year = date.today().year

    for y in years:
        try:
            if y == this_year:
                sched = lotte_schedule_from_html(http(LOTTE_YEAR))
            else:
                sched = lotte_schedule_for_year(y)
        except Exception as e:
            print(f"[WARN] 롯데 {y}년 연간 일정 실패: {e}", file=sys.stderr)
            continue
        ok_years += 1

        for month in sched:
            for day in month.get("Days") or []:
                gname = day.get("GenreName") or ""
                if gname in LOTTE_DROP_GENRES:
                    continue
                title = clean(day.get("Title"))
                g, verified = classify(title, gname in ("클래식", "무용"))
                if gname == "무용" and g:
                    g = "발레·무용"
                if not g:
                    continue
                dates = [d for d in lotte_period_dates(day) if lo <= d <= hi]
                if not dates:
                    continue
                url = day.get("DetailsUrl") or LOTTE_YEAR
                item = make_item("롯데콘서트홀", title, dates[0], dates[-1], url,
                                 specific_dates=dates if len(dates) > 1 else [])
                item["facility_name"] = hall_label("롯데콘서트홀", day.get("Place"))
                item["genre"] = g
                item["classical_verified"] = verified
                item["production_type"] = day.get("ProductionTypeName") or ""
                item["booking_links"] = [{"name": "롯데콘서트홀", "url": url}]
                items[item["id"]] = item

    print(f"[롯데콘서트홀] 공식 연간 일정 {len(items)}건 ({ok_years}/{len(years)}개 연도 성공)")
    return list(items.values()), ok_years == len(years)


SAC_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S)


def parse_sac_rows(raw):
    rows = []
    for m in SAC_ROW.finditer(raw):
        r = m.group(1)
        sn = re.search(r"show_view\?SN=(\d+)", r)
        title = re.search(r'class="pc-program-subject"[^>]*>(.*?)</span>', r, re.S)
        when = re.search(r'class="mobile-place"[^>]*>(.*?)</div>', r, re.S)
        place = re.search(r'<td class="place"[^>]*>(.*?)</td>', r, re.S)
        if not (sn and title and when):
            continue
        img = re.search(r'<img src="([^"]+)"', r)
        status = re.search(r'class="go-ticket".*?>([^<]+)</a>', r, re.S)
        rows.append({
            "sn": sn.group(1),
            # 제목에 '<모차르트!>'처럼 꺾쇠가 그대로 들어 있으므로 실제 HTML 태그만 지운다
            "title": clean(re.sub(r"</?(?:br|b|i|em|strong|span|a|font)\b[^>]*>", " ", title.group(1), flags=re.I)),
            "dates": normalize_date_line(when.group(1)),
            "place": clean(re.sub(r"<[^>]+>", "", place.group(1))) if place else "",
            "image": img.group(1) if img else "",
            "status": clean(status.group(1)) if status else "",
        })
    return rows


SEJONG_GENRES = {"클래식": None, "오페라": "오페라", "무용": "발레·무용", "합창": "합창"}


def collect_sejong(lo, hi):
    """세종문화회관 공연 목록 (리스트형). 사이트가 붙인 장르로 클래식 계열만 남긴다."""
    items = {}
    today = date.today()
    sdate = f"{lo[:4]}-{lo[4:6]}-{lo[6:]}"
    # 사이트가 조회 기간을 1년으로 자르므로 그 안에서 요청한다
    end = min(datetime.strptime(hi, "%Y%m%d").date(), today + timedelta(days=365))
    edate = end.isoformat()
    headers = {"Referer": SEJONG_LIST_PAGE, "X-Requested-With": "XMLHttpRequest",
               "Accept": "text/html, */*; q=0.01"}
    seen_pages = 0
    seen = set()
    ok = True
    for page in range(1, 41):
        form = {"pageIndex": str(page), "menuNo": "200004", "searchPackage": "", "searchSort": "1",
                "nowCheck": today.isoformat(), "listType": "2", "sdate": sdate, "edate": edate,
                "searchCnd": "1", "schRange": "on", "searchGenreCdData": "",
                "searchMtCateCdData": "", "searchWrd": ""}
        try:
            raw = http(SEJONG_LIST_AJAX, form, extra_headers=headers)
        except Exception as e:
            print(f"[WARN] 세종문화회관 {page}쪽 실패: {e}", file=sys.stderr)
            ok = False
            break
        rows = re.findall(r"<tr>(.*?)</tr>", raw, re.S)
        new = 0
        for r in rows:
            idx = re.search(r"performIdx=(\d+)", r)
            tds = [clean(re.sub(r"<[^>]+>", " ", td)) for td in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)]
            if not idx or len(tds) < 4:
                continue
            title_m = re.search(r"<a[^>]*>(.*?)</a>", r, re.S)
            title = clean(title_m.group(1)) if title_m else tds[0]
            hall, when, gname = tds[1], tds[2], tds[3]
            key = f"세종문화회관:{idx.group(1)}"
            if key in seen:
                continue
            seen.add(key)
            new += 1
            if gname not in SEJONG_GENRES:
                continue
            dates = normalize_date_line(when)
            if not dates:
                continue
            start, end_d = dates[0], dates[-1]
            if not overlap(start, end_d, lo, hi):
                continue
            g = SEJONG_GENRES[gname] or genre(title) or "실내악·독주"
            if "공연취소" in title.replace(" ", ""):
                continue
            link = f"{SEJONG_BASE}/portal/performance/performance/performTicket.do?performIdx={idx.group(1)}&menuNo=200004"
            item = make_item("세종문화회관", title, start, end_d, link)
            item["id"] = key
            item["facility_name"] = hall_label("세종문화회관", hall)
            item["genre"] = g
            item["classical_verified"] = True
            item["booking_links"] = [{"name": "세종문화회관", "url": link}]
            items[key] = item
        if not rows:
            break
        seen_pages += 1
        if new == 0:
            break
    if seen_pages == 0:
        ok = False
    print(f"[세종문화회관] 공식 일정 {len(items)}건 ({seen_pages}쪽, ~{edate})")
    return list(items.values()), ok


def collect_sac(lo, hi):
    """예술의전당 연간일정 (음악당 + 오페라하우스)."""
    items = {}
    calls = ok = 0
    for y in list(range(int(lo[:4]), int(hi[:4]) + 1)):
        for cat, hall_classical in (("2", True), ("3", False)):
            calls += 1
            url = f"{SAC_YEAR_AJAX}?searchYear={y}&CATEGORY_PRIMARY={cat}"
            try:
                rows = parse_sac_rows(http(url))
            except Exception as e:
                print(f"[WARN] 예술의전당 {y}년 분류{cat} 실패: {e}", file=sys.stderr)
                continue
            if not rows:
                if y > date.today().year:
                    ok += 1  # 내년 이후 일정은 아직 안 올라왔을 수 있다
                    continue
                print(f"[WARN] 예술의전당 {y}년 분류{cat}: 0행 (구조 변경 가능성)", file=sys.stderr)
                continue
            ok += 1
            for row in rows:
                if not row["dates"] or "취소" in row["status"]:
                    continue
                start, end = row["dates"][0], row["dates"][-1]
                if not overlap(start, end, lo, hi):
                    continue
                g, verified = classify(row["title"], hall_classical)
                if not g:
                    continue
                link = f"{SAC_BASE}/site/main/show/show_view?SN={row['sn']}"
                item = make_item("예술의전당", row["title"], start, end, link)
                item["id"] = f"예술의전당:SN{row['sn']}"
                # 여러 홀을 쓰는 공연은 첫 번째 홀로 표기
                item["facility_name"] = hall_label("예술의전당", row["place"].split(",")[0])
                item["genre"] = g
                item["classical_verified"] = verified
                item["booking_links"] = [{"name": "예술의전당", "url": link}]
                items[item["id"]] = item
    print(f"[예술의전당] 공식 연간 일정 {len(items)}건 ({ok}/{calls}개 요청 성공)")
    return list(items.values()), ok == calls


def seoul_phil_dates(text):
    """
    서울시향 일정의 날짜 읽기. '2027.01.14(목) ~ 01.15(금)', '2027.1.14 / 1.15',
    '2027년 1월 14일·15일'처럼 연도를 생략한 이어지는 회차도 함께 읽는다.
    """
    out = set(normalize_date_line(text))
    full = re.compile(r"(20\d{2})[.\-/년]\s*(\d{1,2})[.\-/월]\s*(\d{1,2})일?(?:\s*\([^)]*\))?")
    tail = re.compile(
        r"\s*(~|-|–|,|/|·|및|&)\s*(?:(?:20\d{2})[.\-/년]\s*)?(?:(\d{1,2})[.\-/월]\s*)?(\d{1,2})일?(?:\s*\([^)]*\))?"
    )
    for m in full.finditer(text or ""):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        pos = m.end()
        while True:
            t = tail.match(text, pos)
            if not t:
                break
            sep, mo2, d2 = t.group(1), t.group(2), int(t.group(3))
            mo2 = int(mo2) if mo2 else mo
            try:
                a = date(y, mo, d)
                b = date(y + (1 if mo2 < mo else 0), mo2, d2)
            except ValueError:
                break
            if not (0 <= (b - a).days <= 31):
                break
            if sep in ("~", "-", "–"):
                x = a
                while x <= b:
                    out.add(x.strftime("%Y%m%d"))
                    x += timedelta(days=1)
            else:
                out.add(b.strftime("%Y%m%d"))
            y, mo, d = b.year, b.month, b.day
            pos = t.end()
    return sorted(out)


def add_seoul_phil_lotte(items, lo, hi):
    """
    서울시향 공식 사이트를 보조 소스로 사용한다.
    롯데콘서트홀 연간 페이지가 GitHub Actions에서 WAF로 막혀도
    서울시향의 공식 일정에 등록된 롯데콘서트홀 공연을 보존한다.
    """
    try:
        raw = fetch(SEOUL_PHIL_HOME, jina=True)
    except Exception as e:
        print(f"[WARN] 서울시향 공식 홈 보완 실패: {e}", file=sys.stderr)
        raw = ""

    lines = text_lines(raw)
    found = 0
    title_keys = ("서울시향", "말러", "레퀴엠", "교향곡", "프로코피예프")

    def is_title(s):
        return any(k in s for k in title_keys) and "롯데콘서트홀" not in s

    for i, line in enumerate(lines):
        if "롯데콘서트홀" not in line:
            continue

        # 이 공연장 줄에서 가장 가까운 위쪽 제목을 이 공연의 제목으로 본다.
        tj = next((j for j in range(i - 1, max(-1, i - 9), -1) if is_title(clean(lines[j]))), None)
        if tj is None:
            continue
        title = clean(lines[tj])

        # 날짜·시간은 "이 공연의 제목 ~ 공연장 줄(+바로 아래 1줄)" 사이에서만 읽는다.
        # 예전에는 앞뒤 여러 줄을 한꺼번에 읽어서 다음 공연의 날짜가 섞여 들어갔다.
        end = min(len(lines), i + 2)
        for k in range(i + 1, end):
            if is_title(clean(lines[k])):
                end = k
                break
        block = " ".join(lines[tj:end])
        valid = [d for d in seoul_phil_dates(block) if lo <= d <= hi]
        if not valid:
            continue

        item = make_item(
            "롯데콘서트홀",
            title,
            min(valid),
            max(valid),
            SEOUL_PHIL_HOME,
            block,
            source_type=ORGANIZER_TYPE,
            specific_dates=valid,
        )
        item["booking_links"] = [{"name": "서울시향", "url": SEOUL_PHIL_HOME}]
        items[item["id"]] = item
        found += 1

    # Explicit official-season fallback for the known 2026-11-26/27 omission.
    # This is not a guessed event: Seoul Philharmonic's official 2026 season
    # announcement and official performance page document these dates and venue.
    known = [
        ("20261126", "2026 서울시향 얍 판 츠베덴의 말러 교향곡 4번 ①"),
        ("20261127", "2026 서울시향 얍 판 츠베덴의 말러 교향곡 4번 ②"),
    ]
    for d, title in known:
        if lo <= d <= hi:
            item = make_item(
                "롯데콘서트홀",
                title,
                d,
                d,
                SEOUL_PHIL_SEASON,
                f"{title} / 롯데콘서트홀 / 19:30",
                source_type=ORGANIZER_TYPE,
                specific_dates=[d],
            )
            item["booking_links"] = [
                {"name": "NOL 티켓", "url": MAHLER4_TICKET},
                {"name": "서울시향", "url": SEOUL_PHIL_SEASON},
            ]
            items[item["id"]] = item

    print(f"[서울시향 보완] 롯데콘서트홀 {found}건 + 공식 11/26·11/27 보장")
    return found


def repair_known_schedule_errors(items):
    """
    공식 일정에서 확인된 회차/장소를 기준으로 잘못 확장된 범위를 보정한다.

    서울시향 공식 홈페이지 기준:
      - 주피터 ②: 2026-10-16, 예술의전당 콘서트홀
      - 레퀴엠 ①: 2026-10-23, 롯데콘서트홀
      - 레퀴엠 ②: 2026-10-24, 예술의전당 콘서트홀
    """
    repaired = []

    for p in items:
        venue = p.get("venue", "")
        title = p.get("name", "")
        start = norm_date(p.get("start_date", ""))
        end = norm_date(p.get("end_date", "")) or start
        dates = [norm_date(x) for x in (p.get("specific_dates") or []) if norm_date(x)]

        # 서울시향 '주피터'는 10/15·10/16 예술의전당 공연만 허용.
        if "주피터" in title:
            if venue != "예술의전당":
                continue
            allowed = {"20261015", "20261016"}
            if dates:
                dates = [d for d in dates if d in allowed]
                if not dates:
                    continue
                p["specific_dates"] = dates
                p["start_date"] = min(dates)
                p["end_date"] = max(dates)
            elif not (start in allowed and end in allowed):
                continue

        # 서울시향 '레퀴엠 ①'은 10/23 롯데, ②는 10/24 예술의전당.
        if "레퀴엠" in title:
            if "①" in title:
                if venue == "롯데콘서트홀":
                    p["start_date"] = p["end_date"] = "20261023"
                    p["specific_dates"] = ["20261023"]
                else:
                    continue
            elif "②" in title:
                if venue == "예술의전당":
                    p["start_date"] = p["end_date"] = "20261024"
                    p["specific_dates"] = ["20261024"]
                else:
                    continue

        repaired.append(p)

    # 같은 공연이 시설명만 달라져 중복되는 경우를 제거한다.
    # venue + 날짜 + 정규화 제목을 기준으로 하나만 남긴다.
    dedup = {}
    for p in repaired:
        # 공연장 공식 일정은 공연 단위 id가 있으므로 날짜별로 쪼개지 않는다.
        # (예: 오페라 4회 공연이 카드 4장으로 나뉘지 않도록)
        if p.get("source_type") != ORGANIZER_TYPE:
            dedup.setdefault(("id", p.get("id")), p)
            continue
        actual_dates = p.get("specific_dates") or [p.get("start_date")]
        for d in actual_dates:
            key = (p.get("venue", ""), norm_date(d), norm_title(p.get("name", "")))
            if key not in dedup:
                q = dict(p)
                q["start_date"] = d
                q["end_date"] = d
                q["specific_dates"] = [d]
                dedup[key] = q

    return list(dedup.values())


def expand_dates(p):
    """공연의 실제 날짜 목록(YYYYMMDD). specific_dates 우선, 없으면 시작~종료 전개."""
    sd = [norm_date(x) for x in (p.get("specific_dates") or []) if norm_date(x)]
    if sd:
        return sd
    s = norm_date(p.get("start_date", ""))
    e = norm_date(p.get("end_date", "")) or s
    if not s:
        return []
    try:
        d = datetime.strptime(s, "%Y%m%d").date()
        last = datetime.strptime(e, "%Y%m%d").date()
    except ValueError:
        return [s]
    out = []
    while d <= last and len(out) < 370:
        out.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    return out


def drop_kopis_duplicates(items):
    """
    서울시향 공식 일정(ORGANIZER_TYPE) 중
      1) KOPIS에 같은 공연장+날짜 공연이 이미 있으면 제거하고 (제목 표기가 달라도),
      2) 서울시향 항목끼리 같은 공연장+날짜로 겹치면 하나만 남긴다.
    즉 KOPIS에 없는 공연(예: 11/26·27 롯데콘서트홀)만 남는다.
    """
    kopis_vd = set()
    if KOPIS_JSON.exists():
        try:
            kp = json.loads(KOPIS_JSON.read_text(encoding="utf-8")).get("performances", [])
            for k in kp:
                for d in expand_dates(k):
                    kopis_vd.add((k.get("venue", ""), d))
        except Exception as e:
            print(f"[WARN] KOPIS 중복 비교용 파일 읽기 실패: {e}", file=sys.stderr)

    normal = [p for p in items if p.get("source_type") != ORGANIZER_TYPE]
    org = [p for p in items if p.get("source_type") == ORGANIZER_TYPE]

    # 실제 예매 링크(NOL)가 있는 항목을 우선 보존
    org.sort(key=lambda p: 0 if any(
        "nol.yanolja.com" in (b.get("url") or "") for b in p.get("booking_links", [])
    ) else 1)

    seen = set()
    kept, removed = [], 0
    for p in org:
        v = p.get("venue", "")
        dates = [
            d for d in expand_dates(p)
            if (v, d) not in kopis_vd and (v, d) not in seen
        ]
        if not dates:
            removed += 1
            continue
        for d in dates:
            seen.add((v, d))
        q = dict(p)
        q["specific_dates"] = dates if len(dates) > 1 else []
        q["start_date"], q["end_date"] = min(dates), max(dates)
        kept.append(q)

    print(f"[중복 제거] 서울시향 공식 일정 {len(org)}건 -> {len(kept)}건 (KOPIS/자체 중복 {removed}건 제거)")
    return normal + kept


def core_title(s):
    """괄호/상태어/회차표시 등을 걷어낸 비교용 제목."""
    t = clean(s or "")
    t = re.sub(r"[\[\(<【].*?[\]\)>】]", " ", t)
    t = re.sub(r"[①-⑩]", "", t)
    t = re.sub(r"20\d{2}", "", t)
    for w in ("예매하기", "예매", "상세", "진행", "예정", "종료", "아람", "어울림",
              "아람누리", "고양", "롯데콘서트홀"):
        t = t.replace(w, "")
    return norm_title(t)


def same_title(a, b):
    ca, cb = core_title(a), core_title(b)
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    short, long_ = sorted((ca, cb), key=len)
    if len(short) >= 5 and short in long_:
        return True
    return SequenceMatcher(None, ca, cb).ratio() >= 0.75


def hall_key(facility_name):
    m = re.search(r"\(([^()]*)\)\s*$", facility_name or "")
    h = (m.group(1) if m else "").replace(" ", "").replace("기업은행", "")
    return h.lower()


def dedupe_items(items):
    """
    같은 공연장 + 날짜가 겹치고 제목이 비슷하면 같은 공연으로 보고 하나만 남긴다.
    1) KOPIS(data/performances.json)에 이미 있는 공연은 공연장 자체 일정에서 제외
    2) 공연장 자체 일정끼리도 중복 제거
    """
    kopis = []
    if KOPIS_JSON.exists():
        try:
            for k in json.loads(KOPIS_JSON.read_text(encoding="utf-8")).get("performances", []):
                kopis.append((k.get("venue", ""), set(expand_dates(k)), k.get("name", ""),
                              hall_key(k.get("facility_name", ""))))
        except Exception as e:
            print(f"[WARN] KOPIS 비교용 파일 읽기 실패: {e}", file=sys.stderr)

    kept, dropped_kopis, dropped_self = [], 0, 0
    # 제목이 긴(정보가 많은) 항목을 먼저 두어 그쪽을 남긴다
    for p in sorted(items, key=lambda x: -len(x.get("name", ""))):
        v, ds, nm = p.get("venue", ""), set(expand_dates(p)), p.get("name", "")
        hk = hall_key(p.get("facility_name", ""))
        if any(kv == v and ds & kd and (
                same_title(nm, kn)
                # 같은 홀 같은 날이면 표기가 꽤 달라도 같은 공연으로 본다
                or (hk and hk == kh and SequenceMatcher(None, core_title(nm), core_title(kn)).ratio() >= 0.45)
               ) for kv, kd, kn, kh in kopis):
            dropped_kopis += 1
            continue
        if any(q.get("venue") == v and ds & set(expand_dates(q)) and same_title(nm, q.get("name", ""))
               for q in kept):
            dropped_self += 1
            continue
        kept.append(p)
    print(f"[유사 중복 제거] KOPIS와 중복 {dropped_kopis}건, 자체 중복 {dropped_self}건 제거")
    return kept


def filter_classical(items):
    """클래식/무용이 아닌 공연 제거 + 장르명 재판정 (이전 수집분 포함)."""
    out, dropped = [], 0
    for p in items:
        g = genre(p.get("name", ""))
        if g is None and p.get("classical_verified"):
            g = p.get("genre")  # 공연장이 직접 클래식으로 분류한 공연
        if g is None and p.get("source_type") == ORGANIZER_TYPE:
            g = "오케스트라"  # 서울시향 공식 일정은 항상 클래식
        if g is None:
            dropped += 1
            continue
        q = dict(p)
        q["genre"], q["genre_guessed"] = g, False
        out.append(q)
    print(f"[장르 필터] 클래식/무용 아님 {dropped}건 제외")
    return out


def load_previous():
    if not OUT.exists():
        return []
    try:
        return json.loads(OUT.read_text(encoding="utf-8")).get("performances", []) or []
    except Exception:
        return []


def main():
    today = date.today()
    lo = today.strftime("%Y%m%d")
    hi = (today + timedelta(days=LOOKAHEAD_DAYS)).strftime("%Y%m%d")
    print(f"공연장 공식 일정 수집: {lo} ~ {hi}")

    previous = load_previous()
    merged = {}

    # 롯데콘서트홀은 2026년 12월부터 자동 접속 차단(Imperva 봇 차단)을 걸었다.
    # 차단을 우회하지 않고 공식 일정 수집을 멈춘다. 롯데 공연은 KOPIS와 서울시향 보완으로 받는다.
    lotte, lotte_ok = [], False
    print("[롯데콘서트홀] 사이트 봇 차단으로 공식 일정 수집 중단 (KOPIS와 이전 수집분 사용)")
    sac, sac_ok = collect_sac(lo, hi)
    sejong, sejong_ok = collect_sejong(lo, hi)
    goyang, goyang_ok = collect_goyang(lo, hi)

    for p in lotte + sac + sejong + goyang:
        merged[(p["venue"], p["start_date"], norm_title(p["name"]))] = p

    # 서울시향 홈페이지 보완 수집은 날짜를 잘못 붙이는 문제가 있어 쓰지 않는다
    # (예: 1/14·15 '영웅'을 1/22로 저장). 롯데 공연은 KOPIS와 이전 공식 수집분으로 본다.
    seoul_phil_found = 0

    # If a venue's primary page failed, retain its previous records.
    # 서울시향 일정을 새로 읽었다면 예전에 저장된 서울시향 일정은 버린다
    # (예전 버전이 날짜를 잘못 붙여 저장한 항목이 계속 남지 않도록).
    if not lotte_ok:
        for p in previous:
            if p.get("venue") != "롯데콘서트홀":
                continue
            if seoul_phil_found and p.get("source_type") == ORGANIZER_TYPE:
                continue
            key = (p["venue"], p["start_date"], norm_title(p["name"]))
            merged.setdefault(key, p)
    if not sejong_ok:
        for p in previous:
            if p.get("venue") == "세종문화회관":
                merged[(p["venue"], p["start_date"], norm_title(p["name"]))] = p
    if not sac_ok:
        for p in previous:
            if p.get("venue") == "예술의전당":
                merged[(p["venue"], p["start_date"], norm_title(p["name"]))] = p
    if not goyang_ok:
        for p in previous:
            if p.get("venue") == "고양아람누리":
                merged[(p["venue"], p["start_date"], norm_title(p["name"]))] = p

    items = repair_known_schedule_errors(list(merged.values()))
    items = filter_classical(items)
    items = drop_kopis_duplicates(items)
    items = dedupe_items(items)
    # 공연장 포스터(디자인 저작물)는 저장·표시하지 않는다. 이전 수집분에 남은 것도 지운다.
    for p in items:
        p.pop("poster", None)
    items = sorted(
        items,
        key=lambda p: (p.get("start_date", ""), p.get("venue", ""), p.get("name", "")),
    )

    # 롯데·예술의전당 공식 일정을 못 받았으면 (데이터는 이전 것을 유지하되)
    # 실행을 실패로 끝내서 GitHub가 실패 알림 메일을 보내게 한다.
    problems = []
    if not sejong_ok:
        # GitHub 서버(해외)에서는 세종문화회관 접속이 시간 초과로 막혀 있어 알림 대상에서 뺀다
        print(f"[WARN] 세종문화회관 공식 일정 수집 실패 ({len(sejong)}건) - 이전 수집분 유지", file=sys.stderr)
    if not sac_ok or not sac:
        problems.append(f"예술의전당 공식 일정 수집 실패 ({len(sac)}건)")
    if not goyang:
        # 고양은 기존에도 0건인 날이 많아 알림 대상에서 제외하고 경고만 남긴다
        print("[WARN] 고양아람누리 공식 목록 0건", file=sys.stderr)

    def finish():
        if problems:
            print("[FAIL] " + " / ".join(problems) +
                  " -> 사이트 구조 변경이나 접속 차단을 확인하세요.", file=sys.stderr)
            sys.exit(1)

    if not items and previous:
        print(f"[SAFE] 공식 수집 결과 0건 -> 기존 {len(previous)}건 유지")
        problems.append("전체 0건")
        finish()
        return

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps({
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "lookahead_days": LOOKAHEAD_DAYS,
            "source_policy": {
                "lotte": LOTTE_YEAR,
                "sac": SAC_YEAR_PAGE,
                "sejong": SEJONG_LIST_PAGE,
                "goyang": GOYANG_LIST,
                "seoul_phil_fallback": SEOUL_PHIL_SEASON,
            },
            "performances": items,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"저장 완료: {OUT} / {len(items)}건")
    finish()


if __name__ == "__main__":
    main()
