import os
"""
전국 950개 농협 대표 홈페이지 -> 각 농협 '공지사항' 게시판 직통 주소 자동 변환기
- config/all_coops.json 의 모든 농협 홈페이지에 병렬 접속(24스레드)하여
  '공지사항' 메뉴 링크 및 K2Web 게시판 번호(fnctId=bbs,fnctNo=...)를 추출합니다.
- 변환 예시:
  http://sjc.nonghyup.com  -->  https://sjc.nonghyup.com/bbs/sjc/15611/artclList.do?layout=unknown
  http://naju.nonghyupi.com --> http://naju.nonghyupi.com/xe/index.php?mid=m6_1
- 결과를 config/all_coops.json 및 data/latest.json(coopTargets)에 영구 저장하므로,
  이후 웹앱에서 클릭해도 바로 공지사항 페이지가 열리고 크롤러도 1초 만에 공지사항만 긁어옵니다.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
ALL_COOPS_PATH = ROOT / "config" / "all_coops.json"
DATA_PATH = ROOT / "data" / "latest.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def safe_get(url: str, timeout: int = 10):
    px = os.getenv("KR_PROXY_URL", "").strip()
    proxies = {"http": px, "https": px} if px else None
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True, proxies=proxies)
        if r.ok:
            return r
    except Exception:
        pass
    if url.startswith("http://"):
        try:
            r = requests.get("https://" + url[7:], headers=HEADERS, timeout=timeout, allow_redirects=True, proxies=proxies)
            if r.ok:
                return r
        except Exception:
            pass
    return None


def find_notice_url(coop: dict) -> dict:
    url = coop.get("url", "")
    if coop.get("isNoticeUrl") or any(k in url.lower() for k in ("artcllist", "boardlist", "bidlist", "mid=m6_1", "mid=m7_1", "martrent")):
        coop["isNoticeUrl"] = True
        return coop

    resp = safe_get(url, timeout=10)
    if not resp:
        return coop

    resp.encoding = resp.apparent_encoding or "utf-8"
    final_url = resp.url
    parsed = urlparse(final_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    soup = BeautifulSoup(resp.text, "lxml")

    # 1. Find best '공지사항' link (excluding 선거 공지사항)
    best_link = None
    best_score = 99
    for a in soup.find_all("a", href=True):
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "#")) or "선거" in txt:
            continue
        full = urljoin(final_url, href)
        if not full.startswith("http"):
            continue
        if txt in ("공지사항", "공지사항/이벤트"):
            score = 0
        elif "공지사항" in txt:
            score = 1
        elif "공지" in txt or "입찰공고" in txt:
            score = 2
        else:
            continue
        if score < best_score:
            best_score = score
            best_link = full

    if best_link:
        # 2. If K2Web subview.do, inspect it once to get direct /bbs/<siteId>/<fnctNo>/artclList.do?layout=unknown
        m_site = re.match(r"^([a-z0-9\-]+)\.nonghyup\.com$", parsed.netloc.lower())
        if m_site and "subview.do" in best_link:
            r2 = safe_get(best_link, timeout=10)
            if r2:
                r2.encoding = r2.apparent_encoding or "utf-8"
                m_bbs = re.search(r"fnctId=bbs,fnctNo=(\d+)", r2.text)
                if m_bbs:
                    coop["url"] = f"{origin}/bbs/{m_site.group(1)}/{m_bbs.group(1)}/artclList.do?layout=unknown"
                    coop["isNoticeUrl"] = True
                    return coop
        coop["url"] = best_link
        coop["isNoticeUrl"] = True
        return coop

    # 3. Fallback: check XE standard /xe/?mid=m6_1 for *.nonghyupi.com
    if "nonghyupi.com" in parsed.netloc.lower():
        for mid in ("m6_1", "m7_1"):
            test_u = f"{origin}/xe/index.php?mid={mid}"
            rt = safe_get(test_u, timeout=8)
            if rt and "공지사항" in rt.text:
                coop["url"] = test_u
                coop["isNoticeUrl"] = True
                return coop

    return coop


def main():
    coops = json.loads(ALL_COOPS_PATH.read_text(encoding="utf-8"))
    resolved = []
    with ThreadPoolExecutor(max_workers=24) as pool:
        futures = [pool.submit(find_notice_url, c) for c in coops]
        for fut in as_completed(futures):
            resolved.append(fut.result())

    resolved.sort(key=lambda x: (not x.get("isNoticeUrl", False), not x.get("priority", False), x.get("region", ""), x.get("name", "")))
    ok_cnt = sum(1 for c in resolved if c.get("isNoticeUrl"))
    ALL_COOPS_PATH.write_text(json.dumps(resolved, ensure_ascii=False, indent=2), encoding="utf-8")

    # Sync into data/latest.json so the web app UI also displays all direct 공지사항 URLs
    data = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {}
    data["coopTargets"] = [
        {"id": c.get("id", ""), "region": c.get("region", ""), "name": c.get("name", ""), "url": c.get("url", ""), "isNoticeUrl": bool(c.get("isNoticeUrl"))}
        for c in resolved
    ]
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Resolved {ok_cnt}/{len(resolved)} Nonghyup sites directly to their 공지사항 board URLs.")


if __name__ == "__main__":
    main()
