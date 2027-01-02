"""
1시간 단위 소·돼지 매입단가(도매 경락가) · 소비자가(소매단가) · 식육포장가격 · 수급신호등 · 권역별 경락가 파서
- 1차(도매 경락가 + 권역별): 축산물품질평가원 공공데이터포털 OpenAPI (EKAPE_API_KEY)
- 2차(소매단가 일자별 추이 + 최신 경락가/소비자가 + 식육포장가격 + 수급상황 신호등):
  축산유통정보 다봄 v3 (https://www.ekapepia.com/v3/...) 공식 페이지 파싱
  * 일자별 소매단가: /v3/price/consumer/periodPrice.do
    - 한우 등심 1등급: livestockType=4301, spec=22, grade=03 (원/100g -> *10 원/kg)
    - 돼지 삼겹살: livestockType=4304, spec=27 (원/100g -> *10 원/kg)
  * 메인 종합(/v3/web/main.do?userGroup=common):
    - 한우/돼지 공식 경락가(결함·등외·제주 제외), 소비자가, 식육포장가격(기준월/주차 포함), 수급상황 신호등
  * 돼지 부분육 식육포장가격(/v3/price/livestock/pig/wholesale/partPrice.do):
    - 최신 주차 기간 문자열(예: 26년 47주 (11/16 ~ 11/22)) 보강
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import xml.etree.ElementTree as ET
try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    requests = None
    BeautifulSoup = None

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "latest.json"
HISTORY_PATH = ROOT / "data" / "price_history.json"

PRICE_BOUNDS = {
    "beef": {"min_w": 12000, "max_w": 45000, "min_r": 60000, "max_r": 220000},
    "pork": {"min_w": 3800, "max_w": 12000, "min_r": 15000, "max_r": 60000},
}

EKAPE_V3_MAIN_URL = "https://www.ekapepia.com/v3/web/main.do?userGroup=common"
EKAPE_V3_CONSUMER_PERIOD_URL = "https://www.ekapepia.com/v3/price/consumer/periodPrice.do"
EKAPE_V3_PIG_PACK_URL = "https://www.ekapepia.com/v3/price/livestock/pig/wholesale/partPrice.do"
EKAPE_CATTLE_AUCT_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/cattle"
EKAPE_PIG_AUCT_URLS = [
    "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/pigGrade",
    "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/pig",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}


def load_dotenv():
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def load_existing() -> dict:
    if DATA_PATH.exists():
        try:
            d = json.loads(DATA_PATH.read_text(encoding="utf-8"))
            d.setdefault("beef", {"label": "한우 (소)", "retailCutLabel": "한우 등심 1등급", "dates": [], "wholesale": [], "retail": [], "marketHeads": []})
            d.setdefault("pork", {"label": "한돈 (돼지)", "retailCutLabel": "돼지 삼겹살", "dates": [], "wholesale": [], "retail": [], "marketHeads": []})
            return d
        except Exception:
            pass
    return {
        "updatedAt": "",
        "beef": {"label": "한우 (소)", "retailCutLabel": "한우 등심 1등급", "dates": [], "wholesale": [], "retail": [], "marketHeads": []},
        "pork": {"label": "한돈 (돼지)", "retailCutLabel": "돼지 삼겹살", "dates": [], "wholesale": [], "retail": [], "marketHeads": []},
        "rentals": [],
    }


def _short_date_sort_key(short_date: str, now: datetime) -> tuple:
    """'MM-DD' 문자열을 연말/연초 경계에서도 올바르게 시간순 정렬."""
    try:
        m, d = map(int, short_date.split("-"))
    except Exception:
        return (0, 0, 0)
    yr = now.year
    # 예: 현재 1월인데 '12-28'이면 작년, 현재 12월인데 '01-02'면 내년(발생 거의 없음)
    if now.month <= 2 and m >= 11:
        yr -= 1
    elif now.month >= 11 and m <= 2:
        yr += 1
    return (yr, m, d)


def resolve_iso_date(date_str: str, anchor: datetime) -> str:
    """'YYYY-MM-DD' 또는 'MM-DD'를 연말/연초 경계를 고려한 'YYYY-MM-DD'로 변환."""
    s = str(date_str or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    yr, m, d = _short_date_sort_key(s, anchor)
    if yr <= 0 or not (1 <= m <= 12) or not (1 <= d <= 31):
        return ""
    return f"{yr:04d}-{m:02d}-{d:02d}"


def _parse_updated_at_kst(raw: str, fallback: datetime) -> datetime:
    if not raw:
        return fallback
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:\s+(\d{2}):(\d{2}))?", str(raw))
    if not m:
        return fallback
    return datetime(
        int(m.group(1)),
        int(m.group(2)),
        int(m.group(3)),
        int(m.group(4) or 0),
        int(m.group(5) or 0),
        tzinfo=KST,
    )


def _valid_price(val, lo: int, hi: int):
    if val is None:
        return None
    try:
        n = int(round(float(val)))
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


def _valid_heads(val):
    if val is None:
        return None
    try:
        n = int(round(float(val)))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def load_price_history(history_path: Path = HISTORY_PATH) -> dict:
    """누적 시세 이력(data/price_history.json)을 {(date, species): record}로 로드."""
    history_map = {}
    if not history_path.exists():
        return history_map
    try:
        payload = json.loads(history_path.read_text(encoding="utf-8"))
        records = payload.get("records") if isinstance(payload, dict) else payload
        if not isinstance(records, list):
            return history_map
        for rec in records:
            if not isinstance(rec, dict):
                continue
            date_s = str(rec.get("date") or "").strip()
            species = str(rec.get("species") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_s) or species not in PRICE_BOUNDS:
                continue
            b = PRICE_BOUNDS[species]
            price_avg = _valid_price(rec.get("price_avg"), b["min_w"], b["max_w"])
            head_count = _valid_heads(rec.get("head_count"))
            retail_price = _valid_price(rec.get("retail_price"), b["min_r"], b["max_r"])
            if price_avg is None and retail_price is None and head_count is None:
                continue
            history_map[(date_s, species)] = {
                "date": date_s,
                "species": species,
                "price_avg": price_avg,
                "head_count": head_count,
                "retail_price": retail_price,
                "updated_at": str(rec.get("updated_at") or ""),
            }
    except Exception as exc:
        print(f"[HISTORY WARN] Failed to load {history_path}: {exc}")
    return history_map


def upsert_history_record(
    history_map: dict,
    iso_date: str,
    species: str,
    now_iso: str,
    price_avg=None,
    head_count=None,
    retail_price=None,
) -> bool:
    """과거 일자별 시세를 유실 없이 누적 upsert (기존 유효값을 None으로 덮어쓰지 않음)."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(iso_date or "")) or species not in PRICE_BOUNDS:
        return False
    b = PRICE_BOUNDS[species]
    w_val = _valid_price(price_avg, b["min_w"], b["max_w"])
    h_val = _valid_heads(head_count)
    r_val = _valid_price(retail_price, b["min_r"], b["max_r"])

    if w_val is None and h_val is None and r_val is None:
        return False

    key = (iso_date, species)
    existing = history_map.get(key)
    if existing is None:
        history_map[key] = {
            "date": iso_date,
            "species": species,
            "price_avg": w_val,
            "head_count": h_val,
            "retail_price": r_val,
            "updated_at": now_iso,
        }
        return True

    changed = False
    if w_val is not None and existing.get("price_avg") != w_val:
        existing["price_avg"] = w_val
        changed = True
    if h_val is not None and existing.get("head_count") != h_val:
        existing["head_count"] = h_val
        changed = True
    if r_val is not None and existing.get("retail_price") != r_val:
        existing["retail_price"] = r_val
        changed = True
    if changed:
        existing["updated_at"] = now_iso
    return changed


def sync_history_from_series(history_map: dict, series: dict, species: str, anchor: datetime, now_iso: str) -> int:
    """latest.json의 beef/pork 시계열을 누적 이력에 병합."""
    if not isinstance(series, dict):
        return 0
    dates = series.get("dates") or []
    ws = series.get("wholesale") or []
    rs = series.get("retail") or []
    hs = series.get("marketHeads") or []
    changed = 0
    for i, sd in enumerate(dates):
        iso_date = resolve_iso_date(sd, anchor)
        if not iso_date:
            continue
        w = ws[i] if i < len(ws) else None
        r = rs[i] if i < len(rs) else None
        h = hs[i] if i < len(hs) else None
        if upsert_history_record(history_map, iso_date, species, now_iso, price_avg=w, head_count=h, retail_price=r):
            changed += 1
    return changed


def save_price_history(history_map: dict, updated_at_kst: str, history_path: Path = HISTORY_PATH):
    """누적 시세 이력을 정렬하여 원자적으로 저장 (길이 절삭 없음)."""
    records = sorted(history_map.values(), key=lambda r: (r["date"], r["species"]))
    payload = {
        "schemaVersion": 1,
        "updatedAt": updated_at_kst,
        "records": records,
    }
    history_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = history_path.with_suffix(history_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(history_path)


def seed_history_from_latest(data_path: Path = DATA_PATH, history_path: Path = HISTORY_PATH) -> int:
    """기존 data/latest.json에서 data/price_history.json을 초기 시드/병합."""
    if not data_path.exists():
        return 0
    data = json.loads(data_path.read_text(encoding="utf-8"))
    now = datetime.now(KST)
    anchor = _parse_updated_at_kst(data.get("updatedAt", ""), now)
    now_iso = anchor.isoformat(timespec="seconds")
    updated_at_kst = data.get("updatedAt") or anchor.strftime("%Y-%m-%d %H:%M KST")

    history_map = load_price_history(history_path)
    changed = 0
    for sp in ("beef", "pork"):
        if isinstance(data.get(sp), dict):
            changed += sync_history_from_series(history_map, data[sp], sp, anchor, now_iso)
    save_price_history(history_map, updated_at_kst, history_path)
    print(f"Seeded {history_path}: total {len(history_map)} records ({changed} added/updated)")
    return len(history_map)


def sanitize_series(series: dict, min_w: int, max_w: int, min_r: int, max_r: int):
    """오염된 이상치 제거."""
    dates = series.get("dates") or []
    ws = series.get("wholesale") or [None] * len(dates)
    rs = series.get("retail") or [None] * len(dates)
    hs = series.get("marketHeads") or [None] * len(dates)
    clean_d, clean_w, clean_r, clean_h = [], [], [], []
    for i, d in enumerate(dates):
        w = ws[i] if i < len(ws) else None
        r = rs[i] if i < len(rs) else None
        h = hs[i] if i < len(hs) else None
        if w is not None and not (min_w <= w <= max_w):
            w = None
        if r is not None and not (min_r <= r <= max_r):
            r = None
        if w is not None or r is not None:
            clean_d.append(d)
            clean_w.append(w)
            clean_r.append(r)
            clean_h.append(h)
    series["dates"] = clean_d
    series["wholesale"] = clean_w
    series["retail"] = clean_r
    series["marketHeads"] = clean_h


def _parse_num(val: str):
    if not val:
        return None
    cleaned = val.replace(",", "").strip()
    try:
        n = float(cleaned)
        return round(n) if n > 0 else None
    except ValueError:
        return None


def _to_int(s: str):
    if not s:
        return None
    cleaned = re.sub(r"[^\d]", "", s)
    return int(cleaned) if cleaned else None


def _first_int_ci(item, preferred_tags):
    tag_map = {(c.tag or "").lower(): (c.text or "").strip() for c in item}
    for tag in preferred_tags:
        val = tag_map.get(tag.lower())
        n = _parse_num(val)
        if n is not None:
            return n
    return None


def _is_excluded_bad_grade(label: str) -> bool:
    if not label:
        return False
    if "제외" in label:
        return False
    return any(bad in label for bad in ("등외", "결함", "제주"))


def _score_row(item, is_beef: bool, heads: int) -> int:
    grade_nm = (item.findtext("gradeNm") or "").strip()
    sex_nm = (item.findtext("judgeSexNm") or "").strip()
    skin_nm = (item.findtext("skinNm") or "").strip()
    score = 0
    if "제외" in grade_nm:
        score += 100
    if grade_nm in ("전체", "합계", "평균", "계", "소계") or any(k in grade_nm for k in ("전체", "합계", "평균")):
        score += 80
    if sex_nm in ("전체", "합계", "계", ""):
        score += 40
    if not is_beef and ("탕박" in skin_nm or "전체" in skin_nm or skin_nm == ""):
        score += 25
    score += min(heads // 100, 30)
    return score


def extract_cattle_regional(item) -> list:
    mapping = [
        ("수도권", "CCityAmt", "CCityCnt"),
        ("중부권", "CCenterAmt", "CCenterCnt"),
        ("영남권", "CEastAmt", "CEastCnt"),
        ("호남권", "CWestAmt", "CWestCnt"),
        ("전국 평균", "CTotAmt", "CTotCnt"),
    ]
    rows = []
    for label, amt_tag, cnt_tag in mapping:
        amt = _first_int_ci(item, (amt_tag,))
        cnt = _first_int_ci(item, (cnt_tag,)) or 0
        if amt and amt >= 15000:
            rows.append({"region": label, "avgPrice": amt, "heads": cnt})
    return rows


def fetch_ekape_auction_day(endpoint: str, api_key: str, ymd: str, extra_params: dict, min_valid: int, max_valid: int, is_beef: bool = True):
    params = {"serviceKey": api_key, "startYmd": ymd, "endYmd": ymd, **extra_params}
    resp = requests.get(endpoint, params=params, timeout=15)
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    result_code = root.findtext(".//resultCode")
    if result_code and result_code not in ("00", "0", "0000"):
        return None
    items = root.findall(".//item")
    if not items:
        return None

    price_tags = (
        ("CTotAmt", "cTotAmt", "totAmt", "avgAmt", "auctAmt", "cattleAmt", "costAmt")
        if is_beef
        else ("CExJejuAmt", "cExJejuAmt", "exJejuAmt", "CTotAmt", "cTotAmt", "totAmt", "avgAmt", "auctAmt", "pigAmt", "costAmt")
    )
    cnt_tags = ("CTotCnt", "cTotCnt", "totCnt", "auctCnt", "cattleCnt", "pigCnt")

    candidates = []
    for item in items:
        breed_nm = (item.findtext("judgeBreedNm") or "").strip()
        if is_beef and breed_nm and "한우" not in breed_nm and breed_nm not in ("전체", "계"):
            continue
        grade_nm = (item.findtext("gradeNm") or "").strip()
        skin_nm = (item.findtext("skinNm") or "").strip()
        if _is_excluded_bad_grade(grade_nm) or _is_excluded_bad_grade(skin_nm):
            continue

        p = _first_int_ci(item, price_tags)
        h = _first_int_ci(item, cnt_tags) or 0
        if p and min_valid <= p <= max_valid:
            sc = _score_row(item, is_beef, h)
            candidates.append((sc, h, p, item, grade_nm, (item.findtext("judgeSexNm") or "").strip(), skin_nm))

    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        sc, h, p, best_item, gnm, snm, sknm = candidates[0]
        res = {
            "avg_price": p,
            "total_heads": h if h > 0 else None,
            "meta": f"grade={gnm or '-'}, sex={snm or '-'}, skin={sknm or '-'}, heads={h}",
        }
        if is_beef:
            reg = extract_cattle_regional(best_item)
            if reg:
                res["regional"] = reg
        return res
    return None


def fetch_ekapepia_retail_history(now: datetime, livestock_type: str, spec: str, grade: str, min_kg: int, max_kg: int) -> dict:
    """축산유통정보 다봄 v3 기간별 소비자가격(원/100g)을 최근 30일치 수집하여 { 'MM-DD': 원/kg } 반환."""
    start_str = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    end_str = now.strftime("%Y-%m-%d")
    params = {
        "aggregationUnit": "DAY",
        "startDate": start_str,
        "endDate": end_str,
        "livestockType": livestock_type,
        "spec": spec,
        "grade": grade,
    }
    out = {}
    try:
        resp = requests.get(EKAPE_V3_CONSUMER_PERIOD_URL, params=params, headers=HEADERS, timeout=18)
        if not resp.ok:
            print(f"[RETAIL PERIOD] HTTP {resp.status_code} ({livestock_type}/{spec})")
            return out
        soup = BeautifulSoup(resp.text, "lxml")
        tbl = soup.find("table")
        if not tbl:
            return out
        for tr in tbl.find_all("tr")[1:]:
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cells) < 2:
                continue
            date_cell, avg_cell = cells[0], cells[1]
            m = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", date_cell)
            if not m:
                m2 = re.search(r"(?:20\d{2}[.\-/])?(\d{1,2})[.\-/](\d{1,2})", date_cell)
                if not m2:
                    continue
                mo, dy = int(m2.group(1)), int(m2.group(2))
            else:
                mo, dy = int(m.group(1)), int(m.group(2))
            val_100g = _to_int(avg_cell)
            if not val_100g:
                continue
            val_kg = val_100g * 10
            if min_kg <= val_kg <= max_kg:
                out[f"{mo:02d}-{dy:02d}"] = val_kg
        print(f"[RETAIL PERIOD OK] type={livestock_type} spec={spec} grade={grade} -> {len(out)} days")
    except Exception as exc:
        print(f"[RETAIL PERIOD WARN] {livestock_type}/{spec}: {exc}")
    return out


def fetch_pig_packaging_week_label() -> str:
    """돼지 식육포장가격 상세 페이지에서 최신 주차 기간(예: '26년 47주 (11/16 ~ 11/22)') 추출."""
    try:
        resp = requests.get(EKAPE_V3_PIG_PACK_URL, headers=HEADERS, timeout=12)
        if not resp.ok:
            return ""
        soup = BeautifulSoup(resp.text, "lxml")
        tbl = soup.find("table")
        if not tbl:
            return ""
        rows = tbl.find_all("tr")
        if len(rows) >= 2:
            first_cell = rows[1].find(["th", "td"])
            if first_cell:
                txt = re.sub(r"\s+", " ", first_cell.get_text(" ", strip=True))
                if "주" in txt:
                    return txt
    except Exception:
        pass
    return ""


def scrape_ekapepia_v3_main(now: datetime) -> dict:
    """축산유통정보 다봄 v3 메인(main.do?userGroup=common)에서 경락가·소비자가·식육포장가격·수급신호등 추출."""
    result = {}
    checked_at = now.strftime("%Y-%m-%d %H:%M KST")
    try:
        resp = requests.get(EKAPE_V3_MAIN_URL, headers=HEADERS, timeout=18)
        if not resp.ok:
            print(f"[EKAPE V3 MAIN] HTTP {resp.status_code}")
            return result
        soup = BeautifulSoup(resp.text, "lxml")
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

        # 1. 한우 경락가격 (전국 결함,등외 제외) + 기준일
        m_bw = re.search(
            r"한우\s*경락가격\s*전국\([^)]*\)\s*([\d,]+)\s*원/kg.*?(\d{2})년\s*(\d{1,2})월\s*(\d{1,2})일\s*\|\s*출처\s*:\s*축산물품질평가원",
            text,
        )
        if m_bw:
            v = _to_int(m_bw.group(1))
            if v and 12000 <= v <= 45000:
                result["beef_wholesale"] = v
                result["beef_wholesale_date"] = f"{int(m_bw.group(3)):02d}-{int(m_bw.group(4)):02d}"

        # 2. 돼지 경락가격 (전국 등외,제주 제외) + 기준일
        m_pw = re.search(
            r"돼지\s*경락가격\s*전국\([^)]*\)\s*([\d,]+)\s*원/kg.*?(\d{2})년\s*(\d{1,2})월\s*(\d{1,2})일\s*\|\s*출처\s*:\s*축산물품질평가원",
            text,
        )
        if m_pw:
            v = _to_int(m_pw.group(1))
            if v and 3500 <= v <= 12000:
                result["pork_wholesale"] = v
                result["pork_wholesale_date"] = f"{int(m_pw.group(3)):02d}-{int(m_pw.group(4)):02d}"

        # 3. 한우 소비자가 (등심 1등급) + 기준일
        m_br = re.search(
            r"한우\s*소비자가\s*등심\(1등급\)\s*([\d,]+)\s*원/100g.*?(\d{2})년\s*(\d{1,2})월\s*(\d{1,2})일\s*\|\s*출처\s*:\s*축산물품질평가원",
            text,
        )
        if m_br:
            v = _to_int(m_br.group(1))
            if v and 5000 <= v <= 30000:
                result["beef_retail_kg"] = v * 10
                result["beef_retail_date"] = f"{int(m_br.group(3)):02d}-{int(m_br.group(4)):02d}"
                result["beef_retail_full_date"] = f"20{m_br.group(2)}-{int(m_br.group(3)):02d}-{int(m_br.group(4)):02d}"

        # 4. 돼지 소비자가 (삼겹살) + 기준일
        m_pr = re.search(
            r"돼지\s*소비자가\s*삼겹살\s*([\d,]+)\s*원/100g.*?(\d{2})년\s*(\d{1,2})월\s*(\d{1,2})일\s*\|\s*출처\s*:\s*축산물품질평가원",
            text,
        )
        if m_pr:
            v = _to_int(m_pr.group(1))
            if v and 1000 <= v <= 10000:
                result["pork_retail_kg"] = v * 10
                result["pork_retail_date"] = f"{int(m_pr.group(3)):02d}-{int(m_pr.group(4)):02d}"
                result["pork_retail_full_date"] = f"20{m_pr.group(2)}-{int(m_pr.group(3)):02d}-{int(m_pr.group(4)):02d}"

        # 5. 식육포장 가격 (한우 1등급 등심 평균 / 돼지 삼겹살)
        pack = {}
        m_pb = re.search(
            r"식육포장\s*가격.*?한우\s*\+?\s*1등급\s*등심\s*평균\s*([\d,]+)\s*원/kg\s*전월\s*대비\s*([\d.]+%)\s*([+-]?[\d,]+)\s*(\d{2}년\s*\d{1,2}월\s*기준)",
            text,
        )
        if m_pb:
            raw_amt = m_pb.group(3).strip()
            sign = -1 if raw_amt.startswith("-") else 1
            amt = (_to_int(raw_amt) or 0) * sign
            pct_str = ("-" if sign < 0 else "+") + m_pb.group(2)
            pack["beef"] = {
                "title": "한우",
                "cut": "1등급 등심 평균",
                "price": _to_int(m_pb.group(1)),
                "unit": "원/kg",
                "changeLabel": "전월 대비",
                "changePct": pct_str,
                "changeAmt": amt,
                "baseDate": m_pb.group(4),
                "updatedAt": checked_at,
            }

        m_pp = re.search(
            r"식육포장\s*가격.*?돼지\s*\+?\s*삼겹살\s*([\d,]+)\s*원/kg\s*전주\s*대비\s*([\d.]+%)\s*([+-]?[\d,]+)\s*(\d{2}년\s*\d{1,2}주차\s*기준)",
            text,
        )
        if m_pp:
            raw_amt = m_pp.group(3).strip()
            sign = -1 if raw_amt.startswith("-") else 1
            amt = (_to_int(raw_amt) or 0) * sign
            pct_str = ("-" if sign < 0 else "+") + m_pp.group(2)
            week_detail = fetch_pig_packaging_week_label()
            base_date_label = f"{week_detail} 기준" if week_detail else m_pp.group(4)
            pack["pork"] = {
                "title": "돼지",
                "cut": "삼겹살",
                "price": _to_int(m_pp.group(1)),
                "unit": "원/kg",
                "changeLabel": "전주 대비",
                "changePct": pct_str,
                "changeAmt": amt,
                "baseDate": base_date_label,
                "updatedAt": checked_at,
            }
        if pack:
            result["packagingPrices"] = pack

        # 6. 수급상황 신호등
        m_sig = re.search(
            r"수급상황\s*신호등.*?한우\s*([\d년,\s]+?)\s*(공급\s*안정|부족\s*주의|과잉\s*주의)\s*([\d년,\s]+?)\s*(공급\s*안정|부족\s*주의|과잉\s*주의)\s*([\d년,\s]+?)\s*(공급\s*안정|부족\s*주의|과잉\s*주의)\s*돼지\s*([\d년,\s]+?)\s*(공급\s*안정|부족\s*주의|과잉\s*주의)\s*([\d년,\s]+?)\s*(공급\s*안정|부족\s*주의|과잉\s*주의)\s*([\d년,\s]+?)\s*(공급\s*안정|부족\s*주의|과잉\s*주의)",
            text,
        )
        if m_sig:
            def _sig_item(term, period, status):
                st = re.sub(r"\s+", "", status)
                color = "yellow" if "주의" in st else ("red" if "경계" in st or "심각" in st else "green")
                return {"term": term, "period": period.strip(), "status": st, "color": color}

            result["supplySignals"] = {
                "beef": [
                    _sig_item("단기", m_sig.group(1), m_sig.group(2)),
                    _sig_item("중기", m_sig.group(3), m_sig.group(4)),
                    _sig_item("장기", m_sig.group(5), m_sig.group(6)),
                ],
                "pork": [
                    _sig_item("단기", m_sig.group(7), m_sig.group(8)),
                    _sig_item("중기", m_sig.group(9), m_sig.group(10)),
                    _sig_item("장기", m_sig.group(11), m_sig.group(12)),
                ],
            }

        print(f"[EKAPE V3 MAIN OK] keys={list(result.keys())}")
    except Exception as exc:
        print(f"[EKAPE V3 MAIN WARN] {exc}")
    return result


def upsert_point(series: dict, short_date: str, now: datetime, wholesale=None, retail=None, heads=None):
    dates = series.setdefault("dates", [])
    series.setdefault("wholesale", [None] * len(dates))
    series.setdefault("retail", [None] * len(dates))
    series.setdefault("marketHeads", [None] * len(dates))
    while len(series["wholesale"]) < len(dates):
        series["wholesale"].append(None)
    while len(series["retail"]) < len(dates):
        series["retail"].append(None)
    while len(series["marketHeads"]) < len(dates):
        series["marketHeads"].append(None)

    if short_date in dates:
        idx = dates.index(short_date)
        if wholesale is not None:
            series["wholesale"][idx] = wholesale
        if retail is not None:
            series["retail"][idx] = retail
        if heads is not None:
            series["marketHeads"][idx] = heads
    else:
        dates.append(short_date)
        series["wholesale"].append(wholesale)
        series["retail"].append(retail)
        series["marketHeads"].append(heads)

    combined = sorted(
        zip(series["dates"], series["wholesale"], series["retail"], series["marketHeads"]),
        key=lambda x: _short_date_sort_key(x[0], now),
    )[-30:]
    series["dates"] = [x[0] for x in combined]
    series["wholesale"] = [x[1] for x in combined]
    series["retail"] = [x[2] for x in combined]
    series["marketHeads"] = [x[3] for x in combined]


def main():
    import sys
    if "--seed-history" in sys.argv:
        seed_history_from_latest()
        return

    load_dotenv()
    now = datetime.now(KST)
    now_iso = now.isoformat(timespec="seconds")
    api_key = os.getenv("EKAPE_API_KEY", "").strip()

    data = load_existing()
    prev_anchor = _parse_updated_at_kst(data.get("updatedAt", ""), now)
    data["updatedAt"] = now.strftime("%Y-%m-%d %H:%M KST")

    # 누적 시세 이력 로드 및 기존 latest.json 병합 (과거 데이터 유실 방지)
    history_map = load_price_history()
    history_changed = 0
    history_changed += sync_history_from_series(history_map, data.get("beef"), "beef", prev_anchor, now_iso)
    history_changed += sync_history_from_series(history_map, data.get("pork"), "pork", prev_anchor, now_iso)

    # 이상치 정리
    sanitize_series(data["beef"], min_w=12000, max_w=45000, min_r=60000, max_r=220000)
    sanitize_series(data["pork"], min_w=3800, max_w=12000, min_r=15000, max_r=60000)

    updated_days = 0
    latest_regional = None

    # 1. 공공데이터포털 OpenAPI 도매 경락가(최근 7일 + 권역별)
    if api_key and "여기에" not in api_key:
        for offset in range(7, -1, -1):
            target_dt = now - timedelta(days=offset)
            ymd = target_dt.strftime("%Y%m%d")
            iso_date = target_dt.strftime("%Y-%m-%d")
            short_date = target_dt.strftime("%m-%d")

            try:
                beef_auct = fetch_ekape_auction_day(
                    EKAPE_CATTLE_AUCT_URL, api_key, ymd,
                    {"breedCd": "024001", "qgradeYn": "N", "defectIncludeYn": "N"},
                    min_valid=18000, max_valid=45000, is_beef=True,
                )
                if beef_auct:
                    upsert_point(
                        data["beef"], short_date, now,
                        wholesale=beef_auct["avg_price"],
                        heads=beef_auct["total_heads"],
                    )
                    if upsert_history_record(
                        history_map, iso_date, "beef", now_iso,
                        price_avg=beef_auct["avg_price"],
                        head_count=beef_auct["total_heads"],
                    ):
                        history_changed += 1
                    if beef_auct.get("regional"):
                        latest_regional = beef_auct["regional"]
                    updated_days += 1
                    print(f"[한우 경락 {short_date}] {beef_auct['avg_price']}원/kg ({beef_auct['meta']})")
            except Exception as exc:
                print(f"[WARN] Beef {ymd} error: {exc}")

            try:
                pork_auct = None
                for _purl in EKAPE_PIG_AUCT_URLS:
                    try:
                        pork_auct = fetch_ekape_auction_day(
                            _purl, api_key, ymd, {"skinYn": "Y"},
                            min_valid=3800, max_valid=12000, is_beef=False,
                        )
                        if pork_auct:
                            break
                    except Exception:
                        continue
                if pork_auct:
                    upsert_point(
                        data["pork"], short_date, now,
                        wholesale=pork_auct["avg_price"],
                        heads=pork_auct["total_heads"],
                    )
                    if upsert_history_record(
                        history_map, iso_date, "pork", now_iso,
                        price_avg=pork_auct["avg_price"],
                        head_count=pork_auct["total_heads"],
                    ):
                        history_changed += 1
                    updated_days += 1
                    print(f"[한돈 경락 {short_date}] {pork_auct['avg_price']}원/kg ({pork_auct['meta']})")
            except Exception as exc:
                print(f"[WARN] Pork {ymd} error: {exc}")
    else:
        print("[INFO] EKAPE_API_KEY 미설정 -> ekapepia.com v3 파싱만 진행합니다.")

    # 2. 축산유통정보 다봄 v3 기간별 소매단가(한우 등심 1등급 / 돼지 삼겹살 최근 30일)
    beef_ret_hist = fetch_ekapepia_retail_history(now, "4301", "22", "03", 60000, 220000)
    for sd, val_kg in beef_ret_hist.items():
        upsert_point(data["beef"], sd, now, retail=val_kg)
        if upsert_history_record(history_map, resolve_iso_date(sd, now), "beef", now_iso, retail_price=val_kg):
            history_changed += 1
        updated_days += 1

    pork_ret_hist = fetch_ekapepia_retail_history(now, "4304", "27", "", 15000, 60000)
    for sd, val_kg in pork_ret_hist.items():
        upsert_point(data["pork"], sd, now, retail=val_kg)
        if upsert_history_record(history_map, resolve_iso_date(sd, now), "pork", now_iso, retail_price=val_kg):
            history_changed += 1
        updated_days += 1

    # 3. 축산유통정보 다봄 v3 메인 공식 기준값 (최신 경락가·소비자가·식육포장가격·수급신호등)
    main_info = scrape_ekapepia_v3_main(now)
    if main_info:
        if main_info.get("beef_wholesale") and main_info.get("beef_wholesale_date"):
            upsert_point(data["beef"], main_info["beef_wholesale_date"], now, wholesale=main_info["beef_wholesale"])
            if upsert_history_record(history_map, resolve_iso_date(main_info["beef_wholesale_date"], now), "beef", now_iso, price_avg=main_info["beef_wholesale"]):
                history_changed += 1
        if main_info.get("pork_wholesale") and main_info.get("pork_wholesale_date"):
            upsert_point(data["pork"], main_info["pork_wholesale_date"], now, wholesale=main_info["pork_wholesale"])
            if upsert_history_record(history_map, resolve_iso_date(main_info["pork_wholesale_date"], now), "pork", now_iso, price_avg=main_info["pork_wholesale"]):
                history_changed += 1
        if main_info.get("beef_retail_kg") and main_info.get("beef_retail_date"):
            upsert_point(data["beef"], main_info["beef_retail_date"], now, retail=main_info["beef_retail_kg"])
            data["beef"]["retailUpdatedDate"] = main_info.get("beef_retail_full_date", "")
            b_iso = main_info.get("beef_retail_full_date") or resolve_iso_date(main_info["beef_retail_date"], now)
            if upsert_history_record(history_map, b_iso, "beef", now_iso, retail_price=main_info["beef_retail_kg"]):
                history_changed += 1
        if main_info.get("pork_retail_kg") and main_info.get("pork_retail_date"):
            upsert_point(data["pork"], main_info["pork_retail_date"], now, retail=main_info["pork_retail_kg"])
            data["pork"]["retailUpdatedDate"] = main_info.get("pork_retail_full_date", "")
            p_iso = main_info.get("pork_retail_full_date") or resolve_iso_date(main_info["pork_retail_date"], now)
            if upsert_history_record(history_map, p_iso, "pork", now_iso, retail_price=main_info["pork_retail_kg"]):
                history_changed += 1
        if main_info.get("packagingPrices"):
            existing_pack = data.get("packagingPrices") or {}
            existing_pack.update(main_info["packagingPrices"])
            data["packagingPrices"] = existing_pack
            data["packagingUpdatedAt"] = now.strftime("%Y-%m-%d %H:%M KST")
        if main_info.get("supplySignals"):
            data["supplySignals"] = main_info["supplySignals"]

    if latest_regional:
        data["beef"]["regional"] = latest_regional
    elif isinstance(data.get("beef"), dict) and not data["beef"].get("regional"):
        data["beef"].pop("regional", None)

    if not data["beef"].get("dates"):
        data.pop("beef", None)
    if not data["pork"].get("dates"):
        data.pop("pork", None)

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    save_price_history(history_map, data["updatedAt"])
    print(f"Saved {DATA_PATH} (updated {updated_days} entries) & {HISTORY_PATH} (total {len(history_map)} records, {history_changed} changed) at {data['updatedAt']}")


if __name__ == "__main__":
    main()
