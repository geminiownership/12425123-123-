"""
전국 모든 농협·축협 홈페이지 주소 자동 수집기
- 농협하나로마트 공식 '농축협 홈페이지' 디렉토리(nhhanaro.co.kr/nahh_70095.do)의
  전국 17개 시·도 전체 페이지를 순회하여 config/all_coops.json 을 생성합니다.
- 참고: 기존 www.nhhanaro.co.kr 은 2026-12-31 18:00 종료 예정(신규: www.nhhanaro.nonghyup.com)이므로
  1회 실행하여 config/all_coops.json 으로 저장해 두면 이후에도 전국 1,100+개 조합 URL을 계속 사용할 수 있습니다.
"""
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "config" / "all_coops.json"
PRIORITY_REGIONS = {"전남", "전북", "충남", "충북"}

# 농협하나로마트 농축협 홈페이지 지역별 카테고리 (nhhanaro.co.kr)
BASE_URL = "https://www.nhhanaro.co.kr/nahh_70350.do?boardId=1&page=1&id=nahh007_010200000000&categoryId=&categoryDepth="
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# 17개 시도 카테고리 ID (페이지 자동 탐색 실패 시 기본 fallback 포함)
FALLBACK_SEED_COOPS = [
    {"region": "전북", "name": "고창부안축협", "url": "http://gblc.nonghyup.com", "priority": True},
    {"region": "전북", "name": "계화농협", "url": "http://gyehwa.nonghyup.com", "priority": True},
    {"region": "전북", "name": "고산농협", "url": "http://www.kosannh.com/", "priority": True},
    {"region": "전북", "name": "고창농협", "url": "http://www.gochnh.com", "priority": True},
    {"region": "전북", "name": "군산농협", "url": "http://gs.nonghyup.com", "priority": True},
    {"region": "충남", "name": "삽교농협", "url": "http://sapgyo.nonghyupi.com", "priority": True},
    {"region": "세종", "name": "남세종농협", "url": "http://namsejong.nonghyup.com", "priority": False},
    {"region": "세종", "name": "조치원농협", "url": "http://jochiwon.nonghyup.com", "priority": False},
]


def fetch_region_links(session: requests.Session) -> list:
    url = "https://www.nhhanaro.co.kr/mbshome/mbs/nahh001/subview.do?id=nahh001_010200000000"
    resp = session.get(url, timeout=20)
    resp.encoding = resp.apparent_encoding or "utf-8"
    soup = BeautifulSoup(resp.text, "lxml")
    links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(strip=True)
        if "nahh_70095.do" in href and "categoryId=" in href:
            full = urljoin(url, href)
            if full not in seen:
                seen.add(full)
                links.append((text, full))
    return links


def parse_directory_page(html: str, default_region: str = "전국") -> tuple:
    soup = BeautifulSoup(html, "lxml")
    rows = []
    for tr in soup.select("table tbody tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) < 3:
            continue
        region = tds[0][:2] if tds[0] else default_region
        name = tds[1]
        a_tag = tr.find("a", href=True)
        site_url = a_tag["href"].strip() if a_tag else tds[2].strip()
        if not site_url.startswith("http"):
            continue
        address = tds[3] if len(tds) > 3 else ""
        rows.append({
            "region": region,
            "name": name,
            "url": site_url,
            "address": address,
            "is_chukhyup": ("축협" in name or "축산" in name or "낙농" in name),
            "priority": region in PRIORITY_REGIONS,
        })

    # Find max page number in pagination
    page_nums = set()
    for a in soup.find_all("a", href=True):
        m = re.search(r"page=(\d+)", a["href"])
        if m:
            page_nums.add(int(m.group(1)))
    max_page = max(page_nums) if page_nums else 1
    return rows, max_page


def main():
    session = requests.Session()
    session.headers.update(HEADERS)
    all_coops = {}

    try:
        region_links = fetch_region_links(session)
        print(f"Found {len(region_links)} regional category links.")
        for label, cat_url in region_links:
            if label == "전체":
                continue
            try:
                r1 = session.get(cat_url, timeout=20)
                r1.encoding = r1.apparent_encoding or "utf-8"
                rows, max_page = parse_directory_page(r1.text, default_region=label[:2])
                for row in rows:
                    all_coops[row["url"]] = row
                for page in range(2, min(max_page + 1, 60)):
                    sep = "&" if "?" in cat_url else "?"
                    rp = session.get(f"{cat_url}{sep}page={page}", timeout=20)
                    rp.encoding = rp.apparent_encoding or "utf-8"
                    p_rows, _ = parse_directory_page(rp.text, default_region=label[:2])
                    if not p_rows:
                        break
                    for row in p_rows:
                        all_coops[row["url"]] = row
                    time.sleep(0.15)
                print(f"[{label}] accumulated total: {len(all_coops)}")
            except Exception as exc:
                print(f"[WARN] Region {label} error: {exc}")
    except Exception as exc:
        print(f"[WARN] Directory discovery error: {exc}")

    # Merge existing saved coops if any so we never lose entries after site migration
    if OUT_PATH.exists():
        try:
            for item in json.loads(OUT_PATH.read_text(encoding="utf-8")):
                all_coops.setdefault(item["url"], item)
        except Exception:
            pass

    for seed in FALLBACK_SEED_COOPS:
        all_coops.setdefault(seed["url"], seed)

    sorted_list = sorted(
        all_coops.values(),
        key=lambda x: (not x.get("priority", False), not x.get("is_chukhyup", False), x.get("region", ""), x.get("name", ""))
    )
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(sorted_list, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(sorted_list)} coops to {OUT_PATH}")


if __name__ == "__main__":
    main()
