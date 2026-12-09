"""
매일 08:00, 12:00, 16:00 (KST) 실행:
전국 농협 하나로마트 정육·축산 수수료매장/임대매장 공고 수집기 (축협 제외)

검증 및 수정 사항:
1. 공지사항 탐색 버그 수정:
   - 기존 board_links 3개 상한 때문에 '선거 공지사항' 등에 밀려 진짜 '공지사항'을 놓치던 버그 해결
   - 전체 <a>를 스캔해 '선거'를 제외하고 '공지사항'/'입찰공고'를 최우선 정렬
   - K2Web 페이지 내 fnctId=bbs,fnctNo=<번호>를 감지해 /bbs/<siteId>/<fnctNo>/artclList.do 직통 탐색 추가
2. 직통 게시물 링크 변환:
   - javascript:jf_viewArtcl('site','bbs','id') -> https://<host>/bbs/<site>/<bbs>/<id>/artclView.do
   - http:// 실패 시 https:// 자동 재시도
3. 2단계 정육·축산 본문/첨부파일 검증:
   - 제목에 (수수료매장/임대매장/임대/입점/모집) + (정육/축산/식육) 모두 있으면 즉시 수집
   - 제목이 일반 '수수료매장/입점업체 모집공고'인 경우 본문 + 첨부파일명(.hwp/.pdf) + 이미지 alt까지 검사해
     정육/축산이 실제로 포함된 건만 수집 (직원 채용 공고 자동 제외)
4. 종료일 미기재 공고: 공고일 + 10일을 기본 마감일로 자동 지정, 사라진 공고는 '공고종료/임대중'으로 영구 보존
"""
import argparse
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "latest.json"
ALL_COOPS_PATH = ROOT / "config" / "all_coops.json"
CUSTOM_TARGETS_PATH = ROOT / "config" / "coop_targets.json"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

MEAT_KEYWORDS = ("정육", "축산", "식육", "한우", "한돈", "정육코너", "정육매장", "축산코너", "축산물")
RENTAL_KEYWORDS = ("수수료매장", "수수료 매장", "임대매장", "임대 매장", "임대", "임차", "입점업체", "입점", "입찰", "모집", "특약매입")
EXCLUDE_KEYWORDS = ("채용", "기간제근로자", "직원 모집", "사원모집", "인턴", "아르바이트", "파트타이머", "선거", "대의원", "기한의 이익", "기한이익", "휴게소")
CLOSED_HINTS = ("마감", "종료", "선정결과", "낙찰", "개찰결과", "계약완료")
EXCLUDE_CHUKHYUP = ("축협", "축산농협", "낙농", "양돈", "양계", "우유")

CENTRAL_PORTALS = [
    {"region": "전국", "name": "농협중앙회 통합 입찰공고", "url": "https://www.nonghyup.com/ecenter/bid/bidList.do"},
    {"region": "전국", "name": "농협하나로유통·농협유통 하나로News", "url": "https://www.nhhanaro.co.kr/user/boardList.do?siteId=nahh001&boardId=33"},
]

NAVER_QUERIES = [
    "하나로마트 수수료매장 정육 모집공고",
    "하나로마트 임대매장 정육 축산",
    "농협 하나로마트 정육코너 입점업체 모집",
    "하나로마트 축산코너 수수료매장 임대",
]


def safe_get(url: str, timeout: int = 6):
    """http:// 접속 실패 시 https:// 로 자동 재시도 (빠른 4초 연결/6초 응답 제한)"""
    px = os.getenv("KR_PROXY_URL", "").strip()
    proxies = {"http": px, "https": px} if px else None
    to = (min(4, timeout), timeout)
    try:
        r = requests.get(url, headers=HEADERS, timeout=to, allow_redirects=True, proxies=proxies)
        if r.ok:
            return r
    except Exception:
        pass
    if url.startswith("http://"):
        try:
            r = requests.get("https://" + url[7:], headers=HEADERS, timeout=to, allow_redirects=True, proxies=proxies)
            if r.ok:
                return r
        except Exception:
            pass
    return None


def classify_title(title: str) -> str:
    t = title.strip()
    if len(t) < 6 or len(t) > 160:
        return "skip"
    if any(ex in t for ex in EXCLUDE_KEYWORDS):
        return "skip"
    if not any(k in t for k in RENTAL_KEYWORDS):
        return "skip"
    if any(k in t for k in MEAT_KEYWORDS):
        return "confirmed"
    if any(k in t for k in ("수수료매장", "수수료 매장", "임대매장", "임대 매장", "입점업체", "특약매입")):
        return "needs_body_check"
    return "skip"


def verify_post_body_has_meat(post_url: str) -> bool:
    """본문 텍스트 + 첨부파일명(.hwp/.pdf) + 이미지 alt/title에서 정육·축산 여부 2차 검증"""
    resp = safe_get(post_url, timeout=10)
    if not resp:
        return False
    resp.encoding = resp.apparent_encoding or "utf-8"
    soup = BeautifulSoup(resp.text, "lxml")
    for tag in soup.select("header, nav, footer, .gnb, .lnb, #header, #footer"):
        tag.decompose()
    chunks = [soup.get_text(" ", strip=True)]
    for a in soup.find_all("a"):
        chunks.append(a.get_text(" ", strip=True))
        chunks.append(a.get("title") or "")
    for img in soup.find_all("img"):
        chunks.append(img.get("alt") or "")
        chunks.append(img.get("title") or "")
    combined = " ".join(chunks)
    return any(k in combined for k in ("정육", "식육", "축산코너", "축산물", "정육코너", "정육매장", "축산"))


def infer_region(text: str, fallback: str = "전국") -> tuple:
    mapping = [
        ("전남", "전라남도", ("전남", "나주", "순천", "여수", "목포", "광양", "해남", "담양", "무안", "영광", "화순", "보성", "고흥", "영암", "장흥", "강진", "완도", "진도", "신안", "함평", "장성", "곡성", "구례")),
        ("전북", "전라북도", ("전북", "전주", "익산", "군산", "정읍", "김제", "남원", "완주", "고창", "부안", "임실", "순창", "진안", "무주", "장수")),
        ("충남", "충청남도", ("충남", "천안", "아산", "서산", "당진", "논산", "공주", "보령", "홍성", "부여", "예산", "태안", "금산", "서천", "청양", "계룡")),
        ("충북", "충청북도", ("충북", "청주", "충주", "제천", "음성", "진천", "괴산", "옥천", "보은", "영동", "증평", "단양")),
        ("세종", "세종특별자치시", ("세종", "조치원")),
        ("대전", "대전광역시", ("대전", "유성", "신탄진", "회덕", "진잠")),
        ("광주", "광주광역시", ("광주",)),
        ("경남", "경상남도", ("경남", "창원", "김해", "진주", "양산", "거제", "통영", "사천", "밀양", "함안", "창녕", "거창", "합천", "하동", "남해", "산청", "함양", "의령", "고성")),
        ("경북", "경상북도", ("경북", "포항", "구미", "경주", "경산", "안동", "김천", "영주", "상주", "영천", "문경", "칠곡", "의성", "성주", "예천", "청도", "고령", "봉화", "울진", "영덕", "청송", "영양", "울릉")),
        ("강원", "강원도", ("강원", "춘천", "원주", "강릉", "동해", "태백", "속초", "삼척", "홍천", "횡성", "영월", "평창", "정선", "철원", "화천", "양구", "인제", "양양")),
        ("경기", "경기도", ("경기", "수원", "용인", "고양", "화성", "성남", "부천", "남양주", "안산", "평택", "안양", "시흥", "파주", "김포", "의정부", "하남", "광명", "군포", "오산", "이천", "안성", "의왕", "양주", "포천", "여주", "동두천", "과천", "구리", "양평", "가평", "연천")),
        ("인천", "인천광역시", ("인천", "강화", "옹진", "부평", "계양", "검단")),
        ("서울", "서울특별시", ("서울", "강남", "서초", "송파", "강동", "강서", "영등포", "관악")),
        ("부산", "부산광역시", ("부산", "해운대", "사상", "기장", "동래", "사하")),
        ("대구", "대구광역시", ("대구", "달성", "수성", "달서", "군위")),
        ("울산", "울산광역시", ("울산", "울주", "언양")),
        ("제주", "제주특별자치도", ("제주", "서귀포", "애월", "한림", "조천", "구좌", "성산", "표선", "안덕", "대정")),
    ]
    for short_r, full_p, kws in mapping:
        if any(k in text for k in kws):
            return short_r, full_p
    for short_r, full_p, _ in mapping:
        if fallback == short_r:
            return short_r, full_p
    return fallback, "전국"


def extract_date_from_text(text: str) -> str:
    if not text:
        return ""
    now = datetime.now(KST)
    # 1) YYYY.MM.DD / YYYY-MM-DD / YYYY/MM/DD
    m = re.search(r"(20[12]\d)\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    # 2) YY.MM.DD (e.g. 26.12.01)
    m2 = re.search(r"(?<!\d)(2[0-9])[.\-/](\d{1,2})[.\-/](\d{1,2})(?!\d)", text)
    if m2:
        return f"20{m2.group(1)}-{int(m2.group(2)):02d}-{int(m2.group(3)):02d}"
    # 3) MM.DD / MM-DD without year (e.g. 06.15 -> 2026-06-15)
    m3 = re.search(r"(?<!\d)(0[1-9]|1[0-2])[.\-/](0[1-9]|[12]\d|3[01])(?!\d)", text)
    if m3:
        mo, dy = int(m3.group(1)), int(m3.group(2))
        yr = now.year if (mo, dy) <= (now.month, now.day) else now.year - 1
        return f"{yr}-{mo:02d}-{dy:02d}"
    return ""


def fetch_post_written_date(post_url: str) -> str:
    """목록에서 작성일을 못 찾았을 때 게시물 상세 페이지에 들어가 '등록일/작성일'을 직접 추출"""
    resp = safe_get(post_url, timeout=10)
    if not resp:
        return ""
    resp.encoding = resp.apparent_encoding or "utf-8"
    soup = BeautifulSoup(resp.text, "lxml")
    for tag in soup.select("header, nav, footer, .gnb, .lnb, #header, #footer"):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    # 우선순위 1: '등록일', '작성일', '게시일', 'Date' 바로 뒤의 날짜
    m_lbl = re.search(r"(?:등록일|작성일|게시일|Date|posted)[^0-9]{0,12}(20[12]\d[.\-/]\d{1,2}[.\-/]\d{1,2})", text, re.IGNORECASE)
    if m_lbl:
        return extract_date_from_text(m_lbl.group(1))
    # 우선순위 2: 본문 상단 800자 내 첫 번째 날짜
    return extract_date_from_text(text[:800])


def extract_date(a_tag, post_url: str = "") -> str:
    # 1) <tr>, <li>, <article>, <dd> 등 목록 행 전체에서 먼저 검색
    row_el = a_tag.find_parent(["tr", "li", "article", "dd"]) or (a_tag.parent.parent if a_tag.parent and a_tag.parent.parent else a_tag.parent)
    row_text = row_el.get_text(" ", strip=True) if row_el else ""
    d = extract_date_from_text(row_text)
    if d:
        return d
    # 2) 목록에 날짜가 없으면 상세 게시물 페이지에 직접 들어가 작성일 추출
    if post_url and post_url.startswith("http"):
        d2 = fetch_post_written_date(post_url)
        if d2:
            return d2
    return ""


def infer_lifecycle(title: str, date_str: str) -> tuple:
    now = datetime.now(KST)
    if not date_str:
        # 날짜를 끝내 못 찾은 글은 오늘 글로 둔갑시키지 않고 마감/날짜미상 처리
        return "공고종료/임대중", "", ""
    is_closed = any(h in title for h in CLOSED_HINTS)
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=KST)
    except Exception:
        return "공고종료/임대중", "", ""
    deadline_dt = dt + timedelta(days=10)
    deadline_str = deadline_dt.strftime("%Y-%m-%d")
    if now.date() > deadline_dt.date():
        is_closed = True
    if is_closed:
        return "공고종료/임대중", deadline_str, (dt + timedelta(days=365)).strftime("%Y-%m-%d")
    return "게시중", deadline_str, ""


def resolve_post_url(a_tag, base_url: str) -> str:
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    href = (a_tag.get("href") or "").strip()
    onclick = (a_tag.get("onclick") or "").strip()
    js_src = href if href.startswith("javascript:") else onclick

    m_k2 = re.search(r"jf_viewArtcl\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]", js_src)
    if m_k2:
        return f"{origin}/bbs/{m_k2.group(1)}/{m_k2.group(2)}/{m_k2.group(3)}/artclView.do"
    if href and not href.startswith(("javascript:", "#")):
        return urljoin(base_url, href)
    return base_url


def make_notice(org: str, title: str, url: str, fallback_region: str, date_str: str, source_site_url: str) -> dict:
    clean_title = re.sub(r"\s+", " ", title).strip()
    item_id = hashlib.md5(f"{org}:{clean_title}".encode("utf-8")).hexdigest()[:12]
    lifecycle, deadline_str, renewal_due = infer_lifecycle(clean_title, date_str)
    reg, prov = infer_region(clean_title + " " + org, fallback_region)
    return {
        "id": f"auto-{item_id}",
        "region": reg,
        "province": prov,
        "org": org,
        "title": clean_title,
        "date": date_str,
        "foundAt": datetime.now(KST).strftime("%Y-%m-%d"),
        "url": url,
        "sourceSiteUrl": source_site_url,
        "lifecycle": lifecycle,
        "disappearedAt": deadline_str,
        "renewalDue": renewal_due,
        "status": "미확인",
        "meetingDate": "",
        "memo": "",
    }


def scan_html_for_notices(html: str, base_url: str, org: str, region: str, source_site_url: str) -> tuple:
    soup = BeautifulSoup(html, "lxml")
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    notices = []
    candidate_boards = []  # (priority_score, url)

    for a in soup.find_all("a", href=True):
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        full_url = resolve_post_url(a, base_url)

        verdict = classify_title(title)
        if verdict == "confirmed" or (verdict == "needs_body_check" and full_url != base_url and verify_post_body_has_meat(full_url)):
            written_date = extract_date(a, full_url)
            notices.append(make_notice(org, title, full_url, region, written_date, source_site_url))
            continue

        # Board discovery: catch 공지사항/입찰/알림/소식 + 농협 CMS 표준 URL 패턴(선거 제외)
        if full_url.startswith("http") and full_url != base_url and "선거" not in title:
            low_u = full_url.lower()
            if title in ("공지사항", "공지사항/이벤트", "입찰공고", "공지/입찰"):
                candidate_boards.append((0, full_url))
            elif any(k in title for k in ("공지", "입찰", "공고")):
                candidate_boards.append((1, full_url))
            elif any(h in low_u for h in ("artcllist", "boardlist", "mid=m6_1", "mid=m7_1", "subview.do", "indexsub.do", "/bbs/")):
                if any(k in title for k in ("알림", "열린마당", "소식", "더보기", "notice", "게시판", "새소식", "홍보", "광장", "커뮤니티")):
                    candidate_boards.append((2, full_url))
                elif any(h in low_u for h in ("artcllist", "boardlist", "mid=m6_1", "mid=m7_1")):
                    candidate_boards.append((3, full_url))

    # Also detect K2Web hidden bbs number (e.g. fnctId=bbs,fnctNo=15611 on sjc.nonghyup.com)
    m_site = re.match(r"^([a-z0-9\-]+)\.nonghyup\.com$", parsed.netloc.lower())
    if m_site:
        site_id = m_site.group(1)
        for bbs_no in set(re.findall(r"fnctId=bbs,fnctNo=(\d+)", html)):
            candidate_boards.append((0, f"{origin}/bbs/{site_id}/{bbs_no}/artclList.do"))

    candidate_boards.sort(key=lambda x: x[0])
    seen_b, ordered_boards = set(), []
    for _, u in candidate_boards:
        if u not in seen_b:
            seen_b.add(u)
            ordered_boards.append(u)
    return notices, ordered_boards[:4]


def _is_direct_board_url(u: str) -> bool:
    low = (u or "").lower()
    return any(h in low for h in ("artcllist.do", "boardlist.do", "mid=m6_1", "mid=m7_1", "subview.do", "/bbs/", "notice"))


def follow_client_redirects(resp, max_hops: int = 2):
    """농협 루트 홈페이지의 JS(location.href) / meta refresh / frame 리다이렉트를 최대 2회 따라감."""
    cur = resp
    for _ in range(max_hops):
        if not cur or not cur.text:
            break
        cur.encoding = cur.apparent_encoding or "utf-8"
        html = cur.text
        # 이미 링크가 충분히 많은 본 페이지면 중단
        if html.lower().count("<a ") >= 15:
            break
        target = None
        m_meta = re.search(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url=([^"\'>\s]+)', html, re.I)
        if m_meta:
            target = m_meta.group(1).strip()
        if not target:
            m_js = re.search(r'(?:window\.|top\.|self\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*["\']([^"\']+)["\']', html, re.I)
            if m_js:
                target = m_js.group(1).strip()
        if not target:
            m_fr = re.search(r'<(?:i?frame)[^>]+src=["\']([^"\']+)["\']', html, re.I)
            if m_fr:
                target = m_fr.group(1).strip()
        if not target or target.startswith("#") or target.lower().startswith("javascript:"):
            break
        next_url = urljoin(cur.url, target)
        if next_url == cur.url:
            break
        nxt = safe_get(next_url, timeout=12)
        if not nxt or "request blocked" in nxt.text.lower():
            break
        cur = nxt
    return cur


def resolve_nonghyup_entry(resp, orig_url: str):
    """루트 도메인에서 링크를 못 찾았을 때 농협 표준 메인/공지 진입 주소를 자동 탐색."""
    cur = follow_client_redirects(resp)
    if cur and cur.text and cur.text.lower().count("<a ") >= 10:
        return cur
    parsed = urlparse(orig_url)
    host = parsed.netloc.lower()
    probes = []
    m_nh = re.match(r"^([a-z0-9\-]+)\.nonghyup\.com$", host)
    if m_nh:
        sid = m_nh.group(1)
        probes = [
            f"https://{host}/{sid}/index.do",
            f"https://{host}/user/indexMain.do?siteId={sid}",
        ]
    elif host.endswith(".nonghyupi.com"):
        probes = [
            f"{parsed.scheme}://{host}/xe/?mid=m6_1",
            f"{parsed.scheme}://{host}/xe/?mid=m7_1",
            f"{parsed.scheme}://{host}/xe/",
        ]
    for p_url in probes:
        r2 = safe_get(p_url, timeout=6)
        if r2 and "request blocked" not in r2.text.lower():
            r2.encoding = r2.apparent_encoding or "utf-8"
            if r2.text.lower().count("<a ") >= 8:
                return r2
    return cur


def crawl_single_site(site: dict, history_pages: int = 3) -> tuple:
    url = site["url"]
    org = site["name"]
    region = site.get("region", "전국")
    found = []
    stat = {
        "name": org,
        "region": region,
        "url": url,
        "status": "blocked_or_error",
        "boards_found": 0,
        "boards_ok": 0,
        "matched": 0,
    }

    resp = safe_get(url, timeout=6)
    if not resp or "request blocked" in resp.text.lower():
        return url, False, found, stat

    resp = resolve_nonghyup_entry(resp, url)
    resp.encoding = resp.apparent_encoding or "utf-8"
    main_notices, board_links = scan_html_for_notices(resp.text, resp.url, org, region, url)
    found.extend(main_notices)
    stat["boards_found"] = len(board_links)
    if board_links:
        stat["discovered_board_url"] = board_links[0]

    # 이미 공지사항/게시판 직통 주소로 접속된 경우(예: mid=m6_1, artclList.do 등) 정상 파싱(ok) 처리
    if not board_links:
        if _is_direct_board_url(resp.url) or _is_direct_board_url(url):
            stat["boards_ok"] = 1
            stat["status"] = "ok"
            stat["discovered_board_url"] = resp.url
        else:
            stat["status"] = "no_board"
        stat["matched"] = len(found)
        return url, True, found, stat

    boards_ok = 0
    for b_url in board_links[:2]:
        for p in range(1, history_pages + 1):
            target_u = b_url if p == 1 else (f"{b_url}&page={p}" if "?" in b_url else f"{b_url}?page={p}")
            rb = safe_get(target_u, timeout=6)
            if not rb or "request blocked" in rb.text.lower():
                break
            boards_ok += 1
            rb.encoding = rb.apparent_encoding or "utf-8"
            b_notices, sub_boards = scan_html_for_notices(rb.text, rb.url, org, region, url)
            found.extend(b_notices)
            if p == 1:
                for sb in sub_boards[:1]:
                    if "artclList.do" in sb and sb != b_url:
                        rsb = safe_get(sb, timeout=6)
                        if rsb and "request blocked" not in rsb.text.lower():
                            boards_ok += 1
                            rsb.encoding = rsb.apparent_encoding or "utf-8"
                            sb_notices, _ = scan_html_for_notices(rsb.text, rsb.url, org, region, url)
                            found.extend(sb_notices)

    stat["boards_ok"] = boards_ok
    stat["matched"] = len(found)
    stat["status"] = "ok" if boards_ok > 0 else "board_error"
    return url, True, found, stat


def search_naver_openapi() -> list:
    cid = os.getenv("NAVER_CLIENT_ID", "").strip()
    csec = os.getenv("NAVER_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        return []
    results = []
    headers = {"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": csec}
    today = datetime.now(KST).strftime("%Y-%m-%d")
    for q in NAVER_QUERIES:
        try:
            resp = requests.get(
                "https://openapi.naver.com/v1/search/webkr.json",
                headers=headers,
                params={"query": q, "display": 25},
                timeout=15,
            )
            if not resp.ok:
                continue
            for item in resp.json().get("items", []):
                title = re.sub(r"<[^>]+>", "", item.get("title", "")).strip()
                link = item.get("link", "")
                if any(ex in title for ex in EXCLUDE_CHUKHYUP):
                    continue
                verdict = classify_title(title)
                if verdict == "confirmed" or (verdict == "needs_body_check" and verify_post_body_has_meat(link)):
                    if not safe_get(link, timeout=8):
                        continue
                    real_d = fetch_post_written_date(link)
                    results.append(make_notice("네이버 전국 웹검색", title, link, "전국", real_d, "naver"))
        except Exception:
            continue
    return results


def notify_telegram(new_items: list, closed_items: list):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or (not new_items and not closed_items):
        return
    lines = []
    if new_items:
        lines.append(f"[신규 농협 정육·축산 임대 공고 {len(new_items)}건]")
        for item in new_items[:10]:
            star = "★" if item["region"] in ("전남", "전북", "충남", "충북", "세종", "대전") else ""
            lines.append(f"- [{item['region']}{star}] {item['title']} ({item['org']})\n  {item['url']}")
    if closed_items:
        lines.append(f"\n[공고 종료·임대중 전환 {len(closed_items)}건]")
        for item in closed_items[:5]:
            lines.append(f"- [{item['region']}] {item['title']} (재공고 예상: {item.get('renewalDue', '-')})")
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "\n".join(lines), "disable_web_page_preview": True},
            timeout=15,
        )
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--priority-only", action="store_true", help="호남·충청권 및 중앙 포털만 스캔")
    parser.add_argument("--workers", type=int, default=24, help="병렬 스레드 수")
    parser.add_argument("--history-pages", type=int, default=3, help="공지사항 과거 페이지 역추적 수")
    args = parser.parse_args()

    sites = list(CENTRAL_PORTALS)
    for p_path in (CUSTOM_TARGETS_PATH, ALL_COOPS_PATH):
        if p_path.exists():
            try:
                loaded = json.loads(p_path.read_text(encoding="utf-8"))
                for s in loaded:
                    if any(ex in s.get("name", "") for ex in EXCLUDE_CHUKHYUP):
                        continue
                    if args.priority_only and p_path == ALL_COOPS_PATH and not s.get("priority"):
                        continue
                    sites.append(s)
            except Exception:
                pass

    unique_sites = list({s["url"]: s for s in sites if s.get("url")}.values())
    print(f"Scanning {len(unique_sites)} Nonghyup sites (축협 제외, history_pages={args.history_pages})...")

    data = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {"rentals": []}
    existing_map = {r["id"]: r for r in data.get("rentals", []) if not any(ex in (r.get("title", "") + r.get("org", "")) for ex in EXCLUDE_KEYWORDS)}
    seen_this_run = set()
    succeeded_sites = set()
    new_items = []

    health_stats = []
    done_cnt = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(crawl_single_site, s, args.history_pages) for s in unique_sites]
        for fut in as_completed(futures):
            site_url, ok, items, stat = fut.result()
            health_stats.append(stat)
            done_cnt += 1
            if done_cnt % 100 == 0 or done_cnt == len(unique_sites):
                ok_so_far = sum(1 for x in health_stats if x["status"] == "ok")
                print(f"[진행] {done_cnt}/{len(unique_sites)} 완료 (게시판 파싱 성공 {ok_so_far}개)", flush=True)
            if ok:
                succeeded_sites.add(site_url)
            for item in items:
                seen_this_run.add(item["id"])
                if item["id"] not in existing_map:
                    existing_map[item["id"]] = item
                    new_items.append(item)
                else:
                    old = existing_map[item["id"]]
                    if item.get("date") != old.get("date"):
                        old["date"] = item["date"]
                        old["disappearedAt"] = item["disappearedAt"]
                        old["lifecycle"] = item["lifecycle"]
                        old["renewalDue"] = item["renewalDue"]
                    if item.get("url") and ("artclView" in item["url"] or "document_srl" in item["url"]):
                        old["url"] = item["url"]

    for item in search_naver_openapi():
        seen_this_run.add(item["id"])
        if item["id"] not in existing_map:
            existing_map[item["id"]] = item
            new_items.append(item)

    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    next_year_str = (datetime.now(KST) + timedelta(days=365)).strftime("%Y-%m-%d")
    newly_closed = []
    for rec in existing_map.values():
        src = rec.get("sourceSiteUrl")
        if src and src in succeeded_sites and rec.get("lifecycle") == "게시중" and rec["id"] not in seen_this_run:
            rec["lifecycle"] = "공고종료/임대중"
            rec["disappearedAt"] = today_str
            if not rec.get("renewalDue"):
                rec["renewalDue"] = next_year_str
            newly_closed.append(rec)

    all_rentals = sorted(existing_map.values(), key=lambda x: x.get("date", ""), reverse=True)[:600]
    data["rentals"] = all_rentals
    data["totalCoopsScanned"] = len(unique_sites)
    data["rentalsUpdatedAt"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 파싱 검증 요약 집계 및 저장 (data/scrape_health.json)
    ok_list = [s for s in health_stats if s["status"] == "ok"]
    no_board_list = [s for s in health_stats if s["status"] == "no_board"]
    board_err_list = [s for s in health_stats if s["status"] == "board_error"]
    blocked_list = [s for s in health_stats if s["status"] == "blocked_or_error"]
    total_cnt = len(health_stats) or 1

    health_report = {
        "checkedAt": data["rentalsUpdatedAt"],
        "summary": {
            "total": len(health_stats),
            "ok": len(ok_list),
            "ok_rate_pct": round(len(ok_list) * 100 / total_cnt, 1),
            "no_board": len(no_board_list),
            "board_error": len(board_err_list),
            "blocked_or_error": len(blocked_list),
        },
        "failed_sites": blocked_list + board_err_list + no_board_list,
    }
    health_path = ROOT / "data" / "scrape_health.json"
    health_path.write_text(json.dumps(health_report, ensure_ascii=False, indent=2), encoding="utf-8")

    # 새로 찾은 공지사항 게시판 주소를 config/all_coops.json에 자동 저장 (다음 실행부터 직통 접속)
    discovered_map = {
        s["url"]: s["discovered_board_url"]
        for s in health_stats
        if s.get("status") == "ok" and s.get("discovered_board_url") and s["discovered_board_url"] != s["url"]
    }
    if discovered_map and ALL_COOPS_PATH.exists():
        try:
            coops_list = json.loads(ALL_COOPS_PATH.read_text(encoding="utf-8"))
            upgraded = 0
            for c in coops_list:
                old_u = c.get("url", "")
                if old_u in discovered_map and not _is_direct_board_url(old_u):
                    c["url"] = discovered_map[old_u]
                    c["isNoticeUrl"] = True
                    upgraded += 1
            if upgraded > 0:
                ALL_COOPS_PATH.write_text(json.dumps(coops_list, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"[AUTO-UPGRADE] config/all_coops.json 공지사항 직통 주소 {upgraded}개 자동 저장 완료")
        except Exception as exc:
            print(f"[WARN] all_coops.json 자동 저장 실패: {exc}")

    print("\n=== [농협 사이트 파싱 검증 결과] ===")
    print(f"- 전체 대상: {len(health_stats)}개")
    print(f"- 정상 파싱 성공(ok): {len(ok_list)}개 ({health_report['summary']['ok_rate_pct']}%)")
    print(f"- 게시판 못 찾음(no_board): {len(no_board_list)}개")
    print(f"- 게시판 접속 실패(board_error): {len(board_err_list)}개")
    print(f"- 접속 차단/오류(blocked_or_error): {len(blocked_list)}개")
    for s in (blocked_list + board_err_list + no_board_list)[:15]:
        print(f"  * [{s['status']}] {s['region']} {s['name']} -> {s['url']}")

    notify_telegram(new_items, newly_closed)
    print(f"Done: {len(new_items)} new, {len(newly_closed)} closed, total={len(all_rentals)}")


if __name__ == "__main__":
    main()
