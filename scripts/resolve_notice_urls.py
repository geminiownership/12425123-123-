"""
전국 ~950개 농협 사이트 공지사항 탭 전체 재파싱 & 직통 주소 변환기
- 기존 URL이 깨졌거나, 단일 게시물(document_srl/artclView/bmode=view/_read.html 등)로 오염되었거나,
  K2Web 래퍼(subview.do)인 경우 모두 루트/메뉴에서 공지사항 탭을 다시 탐색해 직통 게시판 URL로 변환합니다.
- K2Web (*.nonghyup.com): subview.do 내 fnctId=bbs,fnctNo=<번호> 추출 -> https://<host>/bbs/<siteId>/<fnctNo>/artclList.do
- XE (*.nonghyupi.com): <meta refresh url=xe> 추적 후 실제 메뉴에서 공지사항 링크 탐색, 미탐지 시 표준 mid 탐침,
  사이트 폐쇄/404 시 https://<subname>.nonghyup.com 이전 도메인 자동 탐침
- 자체 도메인 (*.co.kr / *.com / *.kr 등): 리다이렉트·프레임 추적 및 공지사항/입찰/알림 게시판 탐색
- 결과를 config/all_coops.json 및 data/latest.json(coopTargets)에 저장합니다.
"""
import argparse
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse
import requests
import urllib3
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ROOT = Path(__file__).resolve().parent.parent
ALL_COOPS_PATH = ROOT / "config" / "all_coops.json"
DATA_PATH = ROOT / "data" / "latest.json"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}

ERROR_MARKERS = (
    "request blocked",
    "원하시는 홈페이지를 찾을 수가 없습니다",
    "페이지를 찾을 수 없습니다",
    "page not found",
    "404 not found",
    "서비스가 종료",
)

SINGLE_POST_RE = re.compile(
    r"(document_srl=|artclview|/article/|read_form|bmode=view|_read\.html|mode=detail|boardseq=|(?:/|^)view\.do|(?:/|^)view\.php|[?&]no=\d+|[?&]idx=\d+)",
    re.IGNORECASE,
)

BOARD_URL_HINTS = (
    "artcllist.do",
    "boardlist.do",
    "bidlist.do",
    "bo_table=",
    "list.html",
    "list.php",
    "announce",
    "notice",
    "/bbs/",
    "mid=m",
    "mid=board",
    "mid=notice",
    "sub1.php",
    "customer_",
    "community",
)


def is_single_post_url(url: str) -> bool:
    return bool(url and SINGLE_POST_RE.search(url))


def is_board_list_url(url: str) -> bool:
    if not url or is_single_post_url(url):
        return False
    low = url.lower()
    return any(h in low for h in BOARD_URL_HINTS)


def is_error_page(resp) -> bool:
    if not resp or not resp.ok:
        return True
    txt = (resp.text or "").lower()
    if len(txt.strip()) < 30:
        return True
    if any(m in txt for m in ERROR_MARKERS):
        return True
    return False


def get_origin_url(url: str) -> str:
    try:
        p = urlparse(url.strip())
        if not p.netloc:
            return url
        scheme = "https" if p.netloc.lower().endswith(".nonghyup.com") else (p.scheme or "http")
        return f"{scheme}://{p.netloc}/"
    except Exception:
        return url


def clean_board_url(url: str) -> str:
    """layout=unknown 및 단일 게시물 파라미터 제거."""
    if not url:
        return ""
    u = re.sub(r"[?&]layout=unknown", "", url.strip(), flags=re.I)
    try:
        p = urlparse(u)
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in ("layout", "document_srl")]
        u = urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q), ""))
    except Exception:
        pass
    return u


def safe_get(url: str, timeout: int = 8):
    px = os.getenv("KR_PROXY_URL", "").strip()
    proxies = {"http": px, "https": px} if px else None
    to = (min(5, timeout), timeout)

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
                    r.encoding = r.apparent_encoding or "utf-8"
                    return r
                break
            except requests.exceptions.SSLError:
                if verify:
                    continue
                break
            except Exception:
                break
    return None


def follow_client_redirects(resp, max_hops: int = 3):
    """<meta refresh>, JS location.href/replace, <frame> 리다이렉트를 따라감."""
    cur = resp
    for _ in range(max_hops):
        if not cur or not cur.text:
            break
        html = cur.text
        if html.lower().count("<a ") >= 15:
            break
        target = None
        m_meta = re.search(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url\s*=\s*([^"\'>\s;]+)', html, re.I)
        if m_meta:
            target = m_meta.group(1).strip()
        if not target:
            m_js = re.search(
                r'(?:window\.|top\.|self\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*["\']([^"\']+)["\']',
                html,
                re.I,
            )
            if m_js:
                cand = m_js.group(1).strip()
                if cand and not cand.startswith("#") and "http://203.233." not in cand:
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
        if not nxt or is_error_page(nxt):
            break
        cur = nxt
    return cur


def extract_k2web_artcl_list(html: str, final_url: str) -> str:
    """K2Web 페이지에서 /bbs/<siteId>/<fnctNo>/artclList.do 직통 주소 추출."""
    parsed = urlparse(final_url)
    host = parsed.netloc.lower()
    m_site = re.match(r"^([a-z0-9\-]+)\.nonghyup\.com$", host)
    if not m_site:
        return ""
    site_id = m_site.group(1)
    origin = f"https://{host}"

    # 1) HTML 내 직접 artclList.do 링크
    m_direct = re.search(r'(/bbs/[a-z0-9\-]+/\d+/artclList\.do)', html, re.I)
    if m_direct:
        return f"{origin}{m_direct.group(1)}"

    # 2) fnctId=bbs,fnctNo=XXXXX 패턴
    fncts = re.findall(r"fnctId=bbs,fnctNo=(\d+)", html)
    for bbs_no in fncts:
        cand = f"{origin}/bbs/{site_id}/{bbs_no}/artclList.do"
        rt = safe_get(cand, timeout=8)
        if rt and not is_error_page(rt):
            return cand
    return ""


def find_best_notice_link_in_html(html: str, final_url: str) -> str:
    """페이지 내 모든 <a> 태그 중 공지사항/입찰공고 게시판 목록 링크 최우선 추출."""
    soup = BeautifulSoup(html, "lxml")
    candidates = []  # (score, url)

    for a in soup.find_all("a", href=True):
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        if any(bad in txt for bad in ("선거", "채용", "개인정보", "약관", "이메일", "신고", "민원")):
            continue
        full = clean_board_url(urljoin(final_url, href))
        if not full.startswith("http") or is_single_post_url(full):
            continue
        # 다른 도메인으로 튀는 배너 링크 방지
        if urlparse(full).netloc.lower() != urlparse(final_url).netloc.lower():
            continue

        low = full.lower()
        score = None
        if txt in ("공지사항", "공지사항/이벤트", "공지/입찰", "공지·알림", "공지 및 행사"):
            score = 0
        elif "공지사항" in txt or "입찰공고" in txt:
            score = 1
        elif any(k in txt for k in ("공지", "공고")) and len(txt) <= 18:
            score = 2
        elif any(k in txt for k in ("새소식", "알림마당", "알림", "소식", "열린마당", "게시판", "커뮤니티", "홍보")) and len(txt) <= 18:
            if any(h in low for h in ("subview.do", "artcllist", "boardlist", "mid=", "bo_table=", "list.", "announce", "notice", "sub", "board", "community")):
                score = 3
        elif any(h in low for h in ("bo_table=notice", "announce", "/notice", "artcllist.do")):
            score = 4

        if score is not None:
            # artclList / boardList / list URL에 가산점
            bonus = 0 if any(h in low for h in ("artcllist", "boardlist", "bo_table=", "mid=", "list.")) else 0.5
            candidates.append((score + bonus, full))

    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def try_resolve_from_homepage(home_url: str) -> tuple:
    """홈페이지 주소에서 공지사항 게시판 직통 주소를 탐색 -> (resolved_url, is_notice, status)."""
    resp = safe_get(home_url, timeout=8)
    parsed = urlparse(home_url)
    host = parsed.netloc.lower()

    # 1) *.nonghyup.com 루트가 404/실패하면 표준 K2Web 메인 경로 탐침
    m_nh = re.match(r"^([a-z0-9\-]+)\.nonghyup\.com$", host)
    if (not resp or is_error_page(resp)) and m_nh:
        sid = m_nh.group(1)
        for probe in (f"https://{host}/{sid}/index.do", f"https://{host}/user/indexMain.do?siteId={sid}"):
            r2 = safe_get(probe, timeout=8)
            if r2 and not is_error_page(r2):
                resp = r2
                break

    # 2) *.nonghyupi.com 이 죽었으면 *.nonghyup.com 이전 여부 탐침
    m_nhi = re.match(r"^(?:www\.)?([a-z0-9\-]+)\.nonghyupi\.com$", host)
    if (not resp or is_error_page(resp)) and m_nhi:
        sid = m_nhi.group(1)
        for probe in (f"https://{sid}.nonghyup.com/", f"https://{sid}.nonghyup.com/{sid}/index.do"):
            r2 = safe_get(probe, timeout=8)
            if r2 and not is_error_page(r2):
                resp = r2
                break

    if not resp or is_error_page(resp):
        return "", False, "unreachable"

    resp = follow_client_redirects(resp)
    if not resp or is_error_page(resp):
        return "", False, "unreachable"

    final_url = resp.url
    final_host = urlparse(final_url).netloc.lower()

    # 3) 페이지 내 공지사항 메뉴 링크 탐색
    best = find_best_notice_link_in_html(resp.text, final_url)
    if best:
        # K2Web subview.do 이면 한 번 더 들어가서 /bbs/<siteId>/<fnctNo>/artclList.do 추출!
        if "subview.do" in best.lower() and final_host.endswith(".nonghyup.com"):
            r_sub = safe_get(best, timeout=8)
            if r_sub and not is_error_page(r_sub):
                artcl = extract_k2web_artcl_list(r_sub.text, r_sub.url)
                if artcl:
                    return artcl, True, "ok_artcl"
                return clean_board_url(r_sub.url), True, "ok_subview"
        # 그 외 게시판 링크 검증
        rb = safe_get(best, timeout=8)
        if rb and not is_error_page(rb):
            rb = follow_client_redirects(rb)
            if rb and not is_error_page(rb):
                if final_host.endswith(".nonghyup.com"):
                    artcl = extract_k2web_artcl_list(rb.text, rb.url)
                    if artcl:
                        return artcl, True, "ok_artcl"
                return clean_board_url(rb.url), True, "ok_board"

    # 4) 메인 HTML 자체에 K2Web fnctId=bbs,fnctNo 가 있으면 바로 추출
    if final_host.endswith(".nonghyup.com"):
        artcl = extract_k2web_artcl_list(resp.text, final_url)
        if artcl:
            return artcl, True, "ok_artcl"

    # 5) XE (*.nonghyupi.com) 표준 mid 탐침
    if "nonghyupi.com" in final_host:
        origin = f"{urlparse(final_url).scheme}://{final_host}"
        for mid in ("m6_1", "m7_1", "m5_1", "m4_1", "m8_1", "notice"):
            test_u = f"{origin}/xe/index.php?mid={mid}"
            rt = safe_get(test_u, timeout=6)
            if rt and not is_error_page(rt) and any(k in rt.text for k in ("공지", "목록", "작성일", "번호", "제목")):
                return test_u, True, "ok_xe_probe"

    # 6) 그누보드 등 일반 CMS 표준 공지 경로 탐침
    origin = f"{urlparse(final_url).scheme}://{final_host}"
    for path in ("/bbs/board.php?bo_table=notice", "/board/free/list.html?board_no=1"):
        test_u = origin + path
        rt = safe_get(test_u, timeout=6)
        if rt and not is_error_page(rt) and any(k in rt.text for k in ("공지", "제목", "작성일")):
            return test_u, True, "ok_cms_probe"

    return clean_board_url(final_url), False, "home_only"


def resolve_single_coop(coop: dict, force: bool = False) -> tuple:
    """단일 농협 사이트 공지사항 주소 검증 및 재파싱 -> (updated_coop, action_tag)."""
    orig_url = (coop.get("url") or "").strip()
    home_url = (coop.get("homeUrl") or get_origin_url(orig_url)).strip()
    coop["homeUrl"] = home_url

    # 1) 현재 URL이 정상 직통 게시판인지 먼저 빠른 검증 (subview.do 와 단일 게시물은 무조건 업그레이드/복구 대상)
    is_subview = "subview.do" in orig_url.lower()
    is_corrupted = is_single_post_url(orig_url)

    if not is_corrupted and not is_subview and is_board_list_url(orig_url):
        r_check = safe_get(orig_url, timeout=8)
        if r_check and not is_error_page(r_check):
            cleaned = clean_board_url(r_check.url if is_board_list_url(r_check.url) else orig_url)
            coop["url"] = cleaned
            coop["isNoticeUrl"] = True
            coop["siteStatus"] = "ok"
            return coop, "verified_ok"

    # 2) subview.do 인 경우 바로 artclList.do 직통 추출 시도 (1 hop으로 고속 업그레이드)
    if is_subview and not is_corrupted:
        r_sub = safe_get(orig_url, timeout=8)
        if r_sub and not is_error_page(r_sub):
            artcl = extract_k2web_artcl_list(r_sub.text, r_sub.url)
            if artcl:
                coop["url"] = artcl
                coop["isNoticeUrl"] = True
                coop["siteStatus"] = "ok"
                return coop, "upgraded_subview"
            # artclList 못 찾았어도 subview 자체가 살아있으면 일단 보존하되 force면 홈에서도 재시도
            if not force:
                coop["url"] = clean_board_url(r_sub.url)
                coop["isNoticeUrl"] = True
                coop["siteStatus"] = "ok"
                return coop, "kept_subview"

    # 3) 루트 홈페이지에서 공지사항 탭 전체 재탐색
    resolved_url, ok_notice, status = try_resolve_from_homepage(home_url)
    if ok_notice and resolved_url:
        coop["url"] = resolved_url
        coop["isNoticeUrl"] = True
        coop["siteStatus"] = "ok"
        return coop, f"resolved_{status}"

    # 4) 루트에서 못 찾았지만 기존 subview.do가 살아있다면 보존
    if is_subview and not is_corrupted:
        r_sub = safe_get(orig_url, timeout=6)
        if r_sub and not is_error_page(r_sub):
            coop["url"] = clean_board_url(r_sub.url)
            coop["isNoticeUrl"] = True
            coop["siteStatus"] = "ok"
            return coop, "kept_subview"

    # 5) 단일 게시물로 오염된 URL은 최소한 루트 홈페이지로 복구
    if is_corrupted:
        coop["url"] = resolved_url or home_url
        coop["isNoticeUrl"] = False
        coop["siteStatus"] = "no_board" if status == "home_only" else "down"
        return coop, "reset_corrupted"

    if resolved_url:
        coop["url"] = resolved_url
    coop["isNoticeUrl"] = False
    coop["siteStatus"] = "no_board" if status == "home_only" else "down"
    return coop, status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="모든 농협(subview.do 및 기존 등록 포함) 공지사항 주소 재검증·재파싱")
    parser.add_argument("--workers", type=int, default=36, help="병렬 스레드 수")
    args = parser.parse_args()

    coops = json.loads(ALL_COOPS_PATH.read_text(encoding="utf-8"))
    print(f"Resolving notice board URLs for {len(coops)} Nonghyup sites (force={args.force}, workers={args.workers})...", flush=True)

    resolved = []
    stats = {}
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(resolve_single_coop, dict(c), args.force) for c in coops]
        for fut in as_completed(futures):
            c_out, tag = fut.result()
            resolved.append(c_out)
            stats[tag] = stats.get(tag, 0) + 1
            done += 1
            if done % 100 == 0 or done == len(coops):
                ok_now = sum(1 for x in resolved if x.get("isNoticeUrl"))
                print(f"[진행] {done}/{len(coops)} 완료 (공지사항 직통 확보: {ok_now}개)", flush=True)

    resolved.sort(key=lambda x: (not x.get("isNoticeUrl", False), not x.get("priority", False), x.get("region", ""), x.get("name", "")))
    ok_cnt = sum(1 for c in resolved if c.get("isNoticeUrl"))
    artcl_cnt = sum(1 for c in resolved if "artcllist.do" in (c.get("url") or "").lower())
    ALL_COOPS_PATH.write_text(json.dumps(resolved, ensure_ascii=False, indent=2), encoding="utf-8")

    # data/latest.json 의 coopTargets 도 동기화
    data = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {}
    data["coopTargets"] = [
        {
            "id": c.get("id", ""),
            "region": c.get("region", ""),
            "name": c.get("name", ""),
            "url": c.get("url", ""),
            "isNoticeUrl": bool(c.get("isNoticeUrl")),
            "siteStatus": c.get("siteStatus", "ok" if c.get("isNoticeUrl") else "down"),
        }
        for c in resolved
    ]
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== [농협 공지사항 주소 재파싱 완료] ===")
    print(f"- 전체: {len(resolved)}개 | 공지사항 직통 확보: {ok_cnt}개 ({round(ok_cnt * 100 / max(len(resolved), 1), 1)}%) | artclList.do 직통: {artcl_cnt}개")
    for k, v in sorted(stats.items(), key=lambda kv: -kv[1]):
        print(f"  * {k}: {v}개")


if __name__ == "__main__":
    main()
