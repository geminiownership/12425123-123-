"""
매일 08:00, 12:00, 16:00 (KST) 실행:
전국 농협 하나로마트 축산·임대·수수료·정육 공고 수집기 (축협 제외)

핵심 개선 사항:
1. 광범위 키워드 수집:
   - 제목에 '축산', '임대', '수수료', '정육' 중 하나라도 포함되면 전부 수집 (채용·선거·금융이체수수료 등 명백한 비임대 공지만 제외)
   - 추가로 '식육' + 임대/입찰/모집 조합 및 '입점업체'/'특약매입' 본문 2차검증 지원
2. 단일 게시물 URL 오염 방지:
   - document_srl / artclView / /article/ / read_form / bmode=view 등 단일 게시물 링크를 게시판 주소로 오인하지 않음
   - K2Web subview.do 접속 시 내부 fnctId=bbs,fnctNo=<번호>를 추출해 /bbs/<siteId>/<fnctNo>/artclList.do 페이지 1~N 직접 순회
3. 제목 정제 & 중복 제거:
   - '공지사항', '새글', 끝부분 날짜 등을 제거하고 동일 게시물 URL 기준 중복 자동 통합
4. 종료일 미기재 공고: 공고일 + 10일을 기본 마감일로 자동 지정, 사라진 공고는 '공고종료/임대중'으로 보존
"""
import argparse
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse
import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "latest.json"
ALL_COOPS_PATH = ROOT / "config" / "all_coops.json"
CUSTOM_TARGETS_PATH = ROOT / "config" / "coop_targets.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}

# 사용자 지정 정확 4대 수집 키워드 (이 외 공고는 수집하지 않음)
STRICT_TARGET_KEYWORDS = (
    "수수료매장", "수수료 매장",
    "축산코너", "축산 코너",
    "정육코너", "정육 코너",
    "임대",
)
MEAT_CATEGORY_KEYWORDS = ("정육", "축산")
FEE_CORNER_CATEGORY_KEYWORDS = ("수수료", "코너")
EXCLUDE_KEYWORDS = (
    "채용", "기간제근로자", "직원 모집", "직원모집", "사원모집", "인턴", "아르바이트", "파트타이머",
    "선거", "대의원", "기한의 이익", "기한이익", "휴게소",
)
# 금융(은행) 이체·송금 수수료 안내 제외
BANKING_FEE_NOISE = (
    "송금수수료", "이체수수료", "금융수수료", "타행송금", "자동화기기 수수료",
    "ATM 수수료", "ATM수수료", "CD/ATM", "제증명 수수료", "제증명발급수수료",
    "수신수수료", "여신수수료", "외환수수료", "카드수수료", "계좌이체 수수료",
)
CLOSED_HINTS = ("마감", "종료", "선정결과", "낙찰", "개찰결과", "계약완료")
EXCLUDE_CHUKHYUP = ("축협", "축산농협", "낙농", "양돈", "양계", "우유")

SINGLE_POST_RE = re.compile(
    r"(document_srl=|artclview|/article/|read_form|bmode=view|_read\.html|mode=detail|boardseq=|(?:/|^)view\.do|(?:/|^)view\.php|[?&]no=\d+|[?&]idx=\d+)",
    re.IGNORECASE,
)

CENTRAL_PORTALS = [
    {"region": "전국", "name": "농협중앙회 통합 입찰공고", "url": "https://www.nonghyup.com/ecenter/bid/bidList.do"},
    {"region": "전국", "name": "농협하나로유통·농협유통 하나로News", "url": "https://www.nhhanaro.co.kr/user/boardList.do?siteId=nahh001&boardId=33"},
]

NAVER_QUERIES = [
    "농협 하나로마트 수수료매장 모집공고",
    "농협 하나로마트 정육코너 축산코너",
    "농협 하나로마트 임대매장 모집공고",
    "농협 임대 공고",
]


def is_single_post_url(u: str) -> bool:
    return bool(u and SINGLE_POST_RE.search(u))


def _is_direct_board_url(u: str) -> bool:
    if not u or is_single_post_url(u):
        return False
    low = u.lower()
    return any(
        h in low
        for h in (
            "artcllist.do", "boardlist.do", "bidlist.do",
            "mid=m", "mid=board", "mid=notice",
            "subview.do", "/bbs/", "notice", "announce",
            "bo_table=", "list.html", "list.php", "sub1.php", "customer_", "community",
        )
    )


def clean_url_for_display(u: str) -> str:
    if not u:
        return ""
    return re.sub(r"[?&]layout=unknown", "", u.strip(), flags=re.I)


def safe_get(url: str, timeout: int = 7):
    """http:// 실패 시 https://, SSL 오류 시 verify=False 재시도."""
    px = os.getenv("KR_PROXY_URL", "").strip()
    proxies = {"http": px, "https": px} if px else None
    to = (min(4, timeout), timeout)

    candidates = [url]
    if url.startswith("http://"):
        candidates.append("https://" + url[7:])
    elif url.startswith("https://") and ".nonghyup.com" not in url.lower():
        candidates.append("http://" + url[8:])

    for cand in candidates:
        for verify in (True, False):
            try:
                r = requests.get(cand, headers=HEADERS, timeout=to, allow_redirects=True, proxies=proxies, verify=verify)
                if r.ok:
                    return r
                break
            except requests.exceptions.SSLError:
                if verify:
                    continue
                break
            except Exception:
                break
    return None


def normalize_title(title: str) -> str:
    t = re.sub(r"\s+", " ", (title or "")).strip()
    t = re.sub(r"^(?:공지사항|새글|NEW|N)\s+", "", t, flags=re.I)
    t = re.sub(r"\s+(?:새글|NEW)$", "", t, flags=re.I)
    # 끝에 붙은 날짜(2026.11.17 또는 10.30) 제거
    t = re.sub(r"\s+(?:20[12]\d[.\-/]\d{1,2}[.\-/]\d{1,2}|\d{2}[.\-/]\d{2})$", "", t).strip()
    # 동일 문구가 두 번 반복된 제목 정제 (예: "공고A 공고A")
    parts = t.split(" ")
    if len(parts) >= 4 and len(parts) % 2 == 0:
        half = len(parts) // 2
        if parts[:half] == parts[half:]:
            t = " ".join(parts[:half])
    return t.strip()


def classify_category(title: str) -> str:
    """3개 비중복 카테고리 분류: 정육·축산('meat') > 수수료·코너('fee_corner') > 일반 임대('lease')."""
    t = normalize_title(title)
    if any(k in t for k in MEAT_CATEGORY_KEYWORDS):
        return "meat"
    if any(k in t for k in FEE_CORNER_CATEGORY_KEYWORDS):
        return "fee_corner"
    return "lease"


def classify_title(title: str) -> str:
    t = normalize_title(title)
    if len(t) < 6 or len(t) > 180:
        return "skip"
    if any(ex in t for ex in EXCLUDE_KEYWORDS):
        return "skip"
    if any(bf in t for bf in BANKING_FEE_NOISE):
        return "skip"
    # 정확 4대 키워드(수수료매장/수수료 매장, 축산코너/축산 코너, 정육코너/정육 코너, 임대)만 수집
    if any(k in t for k in STRICT_TARGET_KEYWORDS):
        return "confirmed"
    return "skip"


def verify_post_body_has_meat(post_url: str) -> bool:
    resp = safe_get(post_url, timeout=8)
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
    return any(k in combined for k in ("정육", "식육", "축산", "임대", "수수료"))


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
    m = re.search(r"(20[12]\d)\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m2 = re.search(r"(?<!\d)(2[0-9])[.\-/](\d{1,2})[.\-/](\d{1,2})(?!\d)", text)
    if m2:
        return f"20{m2.group(1)}-{int(m2.group(2)):02d}-{int(m2.group(3)):02d}"
    m3 = re.search(r"(?<!\d)(0[1-9]|1[0-2])[.\-/](0[1-9]|[12]\d|3[01])(?!\d)", text)
    if m3:
        mo, dy = int(m3.group(1)), int(m3.group(2))
        yr = now.year if (mo, dy) <= (now.month, now.day) else now.year - 1
        return f"{yr}-{mo:02d}-{dy:02d}"
    return ""


def fetch_post_written_date(post_url: str) -> str:
    resp = safe_get(post_url, timeout=8)
    if not resp:
        return ""
    resp.encoding = resp.apparent_encoding or "utf-8"
    soup = BeautifulSoup(resp.text, "lxml")
    for tag in soup.select("header, nav, footer, .gnb, .lnb, #header, #footer"):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    m_lbl = re.search(r"(?:등록일|작성일|게시일|Date|posted)[^0-9]{0,12}(20[12]\d[.\-/]\d{1,2}[.\-/]\d{1,2})", text, re.IGNORECASE)
    if m_lbl:
        return extract_date_from_text(m_lbl.group(1))
    return extract_date_from_text(text[:800])


def extract_date(a_tag, post_url: str = "") -> str:
    row_el = a_tag.find_parent(["tr", "li", "article", "dd"]) or (a_tag.parent.parent if a_tag.parent and a_tag.parent.parent else a_tag.parent)
    row_text = row_el.get_text(" ", strip=True) if row_el else ""
    d = extract_date_from_text(row_text)
    if d:
        return d
    if post_url and post_url.startswith("http"):
        d2 = fetch_post_written_date(post_url)
        if d2:
            return d2
    return ""


def infer_lifecycle(title: str, date_str: str) -> tuple:
    now = datetime.now(KST)
    if not date_str:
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
        return clean_url_for_display(urljoin(base_url, href))
    return clean_url_for_display(base_url)


def make_notice(org: str, title: str, url: str, fallback_region: str, date_str: str, source_site_url: str) -> dict:
    clean_title = normalize_title(title)
    clean_u = clean_url_for_display(url)
    item_id = hashlib.md5(f"{org}:{clean_title}".encode("utf-8")).hexdigest()[:12]
    lifecycle, deadline_str, renewal_due = infer_lifecycle(clean_title, date_str)
    reg, prov = infer_region(clean_title + " " + org, fallback_region)
    return {
        "id": f"auto-{item_id}",
        "region": reg,
        "province": prov,
        "org": org,
        "title": clean_title,
        "category": classify_category(clean_title),
        "date": date_str,
        "foundAt": datetime.now(KST).strftime("%Y-%m-%d"),
        "url": clean_u,
        "sourceSiteUrl": clean_url_for_display(source_site_url),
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

    # 1) K2Web fnctId=bbs,fnctNo=<N> 를 최우선(-1)으로 탐지
    m_site = re.match(r"^([a-z0-9\-]+)\.nonghyup\.com$", parsed.netloc.lower())
    if m_site:
        site_id = m_site.group(1)
        for bbs_no in set(re.findall(r"fnctId=bbs,fnctNo=(\d+)", html)):
            candidate_boards.append((-1, f"https://{parsed.netloc}/bbs/{site_id}/{bbs_no}/artclList.do"))

    for a in soup.find_all("a", href=True):
        raw_title = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        full_url = resolve_post_url(a, base_url)

        verdict = classify_title(raw_title)
        if verdict == "confirmed" or (verdict == "needs_body_check" and full_url != base_url and verify_post_body_has_meat(full_url)):
            written_date = extract_date(a, full_url)
            notices.append(make_notice(org, raw_title, full_url, region, written_date, source_site_url))
            continue

        # 게시판 목록 링크만 후보에 추가 (단일 게시물 링크는 절대 게시판 후보에 넣지 않음!)
        if (
            full_url.startswith("http")
            and full_url != base_url
            and not is_single_post_url(full_url)
            and "선거" not in raw_title
            and urlparse(full_url).netloc.lower() == parsed.netloc.lower()
        ):
            low_u = full_url.lower()
            if raw_title in ("공지사항", "공지사항/이벤트", "입찰공고", "공지/입찰"):
                candidate_boards.append((0, full_url))
            elif any(k in raw_title for k in ("공지사항", "입찰공고")) and len(raw_title) <= 20:
                candidate_boards.append((1, full_url))
            elif any(k in raw_title for k in ("공지", "입찰", "공고")) and len(raw_title) <= 14:
                candidate_boards.append((2, full_url))
            elif any(h in low_u for h in ("artcllist", "boardlist", "mid=m6_1", "mid=m7_1", "mid=m5_1", "bo_table=notice", "announce")):
                candidate_boards.append((2, full_url))
            elif any(h in low_u for h in ("subview.do", "/bbs/", "list.html", "list.php")):
                if any(k in raw_title for k in ("알림", "열린마당", "소식", "새소식", "공지", "게시판")):
                    candidate_boards.append((3, full_url))

    candidate_boards.sort(key=lambda x: x[0])
    seen_b, ordered_boards = set(), []
    for _, u in candidate_boards:
        cu = clean_url_for_display(u)
        if cu not in seen_b:
            seen_b.add(cu)
            ordered_boards.append(cu)
    return notices, ordered_boards[:4]


def follow_client_redirects(resp, max_hops: int = 3):
    cur = resp
    for _ in range(max_hops):
        if not cur or not cur.text:
            break
        cur.encoding = cur.apparent_encoding or "utf-8"
        html = cur.text
        if html.lower().count("<a ") >= 15:
            break
        target = None
        m_meta = re.search(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url\s*=\s*([^"\'>\s;]+)', html, re.I)
        if m_meta:
            target = m_meta.group(1).strip()
        if not target:
            m_js = re.search(r'(?:window\.|top\.|self\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*["\']([^"\']+)["\']', html, re.I)
            if m_js:
                cand = m_js.group(1).strip()
                if cand and "http://203.233." not in cand:
                    target = cand
        if not target:
            m_fr = re.search(r'<frame[^>]+src=["\']([^"\']+)["\']', html, re.I)
            if m_fr:
                target = m_fr.group(1).strip()
        if not target or target.startswith("#") or target.lower().startswith("javascript:"):
            break
        next_url = urljoin(cur.url, target)
        if next_url == cur.url:
            break
        nxt = safe_get(next_url, timeout=8)
        if not nxt or "request blocked" in nxt.text.lower():
            break
        cur = nxt
    return cur


def resolve_nonghyup_entry(resp, orig_url: str):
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
            f"{parsed.scheme}://{host}/xe/index.php?mid=m6_1",
            f"{parsed.scheme}://{host}/xe/index.php?mid=m7_1",
            f"{parsed.scheme}://{host}/xe/index.php?mid=m5_1",
            f"{parsed.scheme}://{host}/xe/",
        ]
    for p_url in probes:
        r2 = safe_get(p_url, timeout=6)
        if r2 and "request blocked" not in r2.text.lower():
            r2.encoding = r2.apparent_encoding or "utf-8"
            if r2.text.lower().count("<a ") >= 8:
                return r2
    return cur


def add_page_param(url: str, page: int) -> str:
    if page <= 1:
        return url
    p = urlparse(url)
    qs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() != "page"]
    qs.append(("page", str(page)))
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(qs), ""))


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

    resp = safe_get(url, timeout=7)
    if not resp or "request blocked" in resp.text.lower() or "찾을 수가 없습니다" in resp.text:
        return url, False, found, stat

    resp = resolve_nonghyup_entry(resp, url)
    resp.encoding = resp.apparent_encoding or "utf-8"
    main_notices, board_links = scan_html_for_notices(resp.text, resp.url, org, region, url)
    found.extend(main_notices)
    stat["boards_found"] = len(board_links)

    # K2Web artclList.do 를 찾았으면 최우선으로 기록
    artcl_boards = [b for b in board_links if "artcllist.do" in b.lower()]
    if artcl_boards:
        stat["discovered_artcl_url"] = artcl_boards[0]

    # 이미 직통 게시판 목록 URL(subview.do 제외)에 접속한 경우: 해당 URL 자체를 1~N페이지 순회!
    already_direct = _is_direct_board_url(resp.url) and "subview.do" not in resp.url.lower()
    if already_direct:
        boards_ok = 1
        for p in range(2, history_pages + 1):
            rb = safe_get(add_page_param(resp.url, p), timeout=7)
            if not rb or "request blocked" in rb.text.lower():
                break
            boards_ok += 1
            rb.encoding = rb.apparent_encoding or "utf-8"
            b_notices, _ = scan_html_for_notices(rb.text, rb.url, org, region, url)
            found.extend(b_notices)
        stat["boards_ok"] = boards_ok
        stat["matched"] = len(found)
        stat["status"] = "ok"
        return url, True, found, stat

    if not board_links:
        if _is_direct_board_url(resp.url) or _is_direct_board_url(url):
            stat["boards_ok"] = 1
            stat["status"] = "ok"
        else:
            stat["status"] = "no_board"
        stat["matched"] = len(found)
        return url, True, found, stat

    # subview.do 나 루트 홈페이지인 경우: 발견된 게시판(artclList.do 최우선) 1~N페이지 순회
    target_boards = artcl_boards[:1] if artcl_boards else board_links[:2]
    boards_ok = 0
    for b_url in target_boards:
        for p in range(1, history_pages + 1):
            target_u = add_page_param(b_url, p)
            rb = safe_get(target_u, timeout=7)
            if not rb or "request blocked" in rb.text.lower():
                break
            boards_ok += 1
            rb.encoding = rb.apparent_encoding or "utf-8"
            b_notices, sub_boards = scan_html_for_notices(rb.text, rb.url, org, region, url)
            found.extend(b_notices)
            if p == 1 and "subview.do" in b_url.lower():
                for sb in sub_boards[:1]:
                    if "artcllist.do" in sb.lower() and sb != b_url:
                        stat["discovered_artcl_url"] = sb
                        for sp_i in range(1, history_pages + 1):
                            rsb = safe_get(add_page_param(sb, sp_i), timeout=7)
                            if not rsb or "request blocked" in rsb.text.lower():
                                break
                            boards_ok += 1
                            rsb.encoding = rsb.apparent_encoding or "utf-8"
                            sb_notices, _ = scan_html_for_notices(rsb.text, rsb.url, org, region, url)
                            found.extend(sb_notices)
                        break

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
        lines.append(f"[신규 농협 축산·임대·수수료·정육 공고 {len(new_items)}건]")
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


def canonical_post_key(item: dict) -> str:
    """직통 게시물 URL이 있으면 URL 기반 중복 제거 키 생성."""
    u = clean_url_for_display(item.get("url") or "")
    if u and is_single_post_url(u):
        return "url:" + u.lower()
    return "id:" + item["id"]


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
    print(f"Scanning {len(unique_sites)} Nonghyup sites (키워드: 수수료매장/축산코너/정육코너/임대, history_pages={args.history_pages})...", flush=True)

    data = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {"rentals": []}

    # 기존 데이터 로드 + 기준 미충족 자동수집 공고 정리 + 동일 게시물 URL 중복 정리
    existing_map = {}
    url_to_id = {}
    for r in data.get("rentals", []):
        is_manual = str(r.get("id", "")).startswith("usr-") or bool(r.get("_userEdited"))
        r["title"] = normalize_title(r.get("title", ""))
        r["url"] = clean_url_for_display(r.get("url", ""))
        if not is_manual:
            if any(ex in (r.get("title", "") + r.get("org", "")) for ex in EXCLUDE_KEYWORDS):
                continue
            if classify_title(r["title"]) != "confirmed":
                continue
        r["category"] = classify_category(r["title"])
        ckey = canonical_post_key(r)
        if ckey.startswith("url:") and ckey in url_to_id:
            prev_id = url_to_id[ckey]
            if len(r["title"]) < len(existing_map[prev_id]["title"]):
                existing_map[prev_id]["title"] = r["title"]
            continue
        existing_map[r["id"]] = r
        if ckey.startswith("url:"):
            url_to_id[ckey] = r["id"]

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
                print(f"[진행] {done_cnt}/{len(unique_sites)} 완료 (게시판 파싱 성공 {ok_so_far}개, 누적 신규 {len(new_items)}건)", flush=True)
            if ok:
                succeeded_sites.add(site_url)
            for item in items:
                ckey = canonical_post_key(item)
                matched_id = item["id"] if item["id"] in existing_map else url_to_id.get(ckey)
                if matched_id:
                    seen_this_run.add(matched_id)
                    old = existing_map[matched_id]
                    if item.get("date") and item.get("date") != old.get("date"):
                        old["date"] = item["date"]
                        old["disappearedAt"] = item["disappearedAt"]
                        old["lifecycle"] = item["lifecycle"]
                        old["renewalDue"] = item["renewalDue"]
                    if item.get("url") and is_single_post_url(item["url"]):
                        old["url"] = item["url"]
                else:
                    seen_this_run.add(item["id"])
                    existing_map[item["id"]] = item
                    if ckey.startswith("url:"):
                        url_to_id[ckey] = item["id"]
                    new_items.append(item)

    for item in search_naver_openapi():
        ckey = canonical_post_key(item)
        if item["id"] not in existing_map and ckey not in url_to_id:
            seen_this_run.add(item["id"])
            existing_map[item["id"]] = item
            if ckey.startswith("url:"):
                url_to_id[ckey] = item["id"]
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

    all_rentals = sorted(existing_map.values(), key=lambda x: x.get("date", ""), reverse=True)[:2000]
    data["rentals"] = all_rentals
    data["totalCoopsScanned"] = len(unique_sites)
    data["rentalsUpdatedAt"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    ok_list = [s for s in health_stats if s["status"] == "ok"]
    no_board_list = [s for s in health_stats if s["status"] == "no_board"]
    board_err_list = [s for s in health_stats if s["status"] == "board_error"]
    blocked_list = [s for s in health_stats if s["status"] == "blocked_or_error"]
    total_cnt = len(health_stats) or 1

    health_report = {
        "checkedAt": data["rentalsUpdatedAt"],
        "vpnVerified": os.getenv("KR_VPN_VERIFIED", "") == "1",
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

    # 각 농협 사이트 작동 상태(ok / no_board / down) 및 검증된 artclList.do 직통 주소 동기화
    stat_by_url = {s["url"]: s for s in health_stats}
    artcl_map = {
        s["url"]: s["discovered_artcl_url"]
        for s in health_stats
        if s.get("status") == "ok"
        and s.get("discovered_artcl_url")
        and "artcllist.do" in s["discovered_artcl_url"].lower()
        and not is_single_post_url(s["discovered_artcl_url"])
    }
    if ALL_COOPS_PATH.exists():
        try:
            coops_list = json.loads(ALL_COOPS_PATH.read_text(encoding="utf-8"))
            upgraded = 0
            for c in coops_list:
                old_u = c.get("url", "")
                st_info = stat_by_url.get(old_u)
                if st_info:
                    raw_st = st_info.get("status", "")
                    if raw_st == "ok":
                        c["siteStatus"] = "ok"
                    elif raw_st == "no_board":
                        c["siteStatus"] = "no_board"
                    else:
                        c["siteStatus"] = "down"
                if old_u in artcl_map and "artcllist.do" not in old_u.lower():
                    c["url"] = artcl_map[old_u]
                    c["isNoticeUrl"] = True
                    c["siteStatus"] = "ok"
                    upgraded += 1
            ALL_COOPS_PATH.write_text(json.dumps(coops_list, ensure_ascii=False, indent=2), encoding="utf-8")
            # latest.json 의 coopTargets 에도 siteStatus 동기화 (웹 UI에서 '사이트 미작동' 즉시 표기)
            data["coopTargets"] = [
                {
                    "id": c.get("id", ""),
                    "region": c.get("region", ""),
                    "name": c.get("name", ""),
                    "url": c.get("url", ""),
                    "isNoticeUrl": bool(c.get("isNoticeUrl")),
                    "siteStatus": c.get("siteStatus", "ok" if c.get("isNoticeUrl") else "down"),
                }
                for c in coops_list
            ]
            DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            if upgraded > 0:
                print(f"[AUTO-UPGRADE] config/all_coops.json artclList.do 직통 주소 {upgraded}개 업그레이드 완료")
        except Exception as exc:
            print(f"[WARN] all_coops.json 상태 동기화 실패: {exc}")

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
