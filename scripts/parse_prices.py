"""
1시간 단위 소·돼지 매입단가(도매 경락가) · 소비자가 · 식육포장가격 · 수급상황 신호등 파서
- 1차(최우선): 축산물품질평가원 축산유통정보 메인(ekapepia.com) 공식 기준값 파싱
- 2차(보조/추이): 공공데이터포털 OpenAPI (EKAPE_API_KEY)
  * 핵심 수정: 한우 경락가는 제주축협(c_1101Amt)이 아닌 전국 전체 평균(CTotAmt, CTotCnt)만 사용
  * defectIncludeYn=N (결함·등외 제외), 한우 품종(judgeBreedNm=한우) 필터
  * 기존 latest.json에 남아 있던 오류 수치(한우 < 18,000원, 돼지 < 4,200원) 자동 정리
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import xml.etree.ElementTree as ET
import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "latest.json"

EKAPE_HOME_URL = "https://www.ekapepia.com/home/homeIndex.do"
EKAPE_CATTLE_AUCT_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/cattle"
EKAPE_PIG_AUCT_URLS = [
    "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/pigGrade",
    "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/pig",
    "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/pigJejuGrade",
]
EKAPE_RETAIL_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade/retailPrice"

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


def sanitize_series(series: dict, min_w: int, max_w: int, min_r: int, max_r: int):
    """이전 파서 버그(제주축협 c_1101Amt ~16,000원, 돼지 등외 ~3,000원 등)로 오염된 수치 제거."""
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


def _to_int(s: str):
    if not s:
        return None
    cleaned = re.sub(r"[^\d]", "", s)
    return int(cleaned) if cleaned else None


def scrape_ekapepia_main() -> dict:
    """축산물품질평가원 메인(ekapepia.com/home/homeIndex.do)에서 공식 경락가/소비자가/포장가 추출."""
    result = {}
    try:
        resp = requests.get(EKAPE_HOME_URL, headers=HEADERS, timeout=15)
        if not resp.ok:
            print(f"[EKAPE HOME] HTTP {resp.status_code}")
            return result
        text = BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True)
        text = re.sub(r"\s+", " ", text)

        m_bw = re.search(r"한우\s*경락가격.{0,30}?([\d,]{5,6})\s*원/kg", text)
        if m_bw:
            v = _to_int(m_bw.group(1))
            if v and 18000 <= v <= 42000:
                result["beef_wholesale"] = v

        m_pw = re.search(r"돼지\s*경락가격.{0,30}?([\d,]{4,5})\s*원/kg", text)
        if m_pw:
            v = _to_int(m_pw.group(1))
            if v and 4200 <= v <= 10000:
                result["pork_wholesale"] = v

        m_br = re.search(r"한우\s*소비자가.{0,30}?([\d,]{4,6})\s*원/100g", text)
        if m_br:
            v = _to_int(m_br.group(1))
            if v and 7000 <= v <= 25000:
                result["beef_retail_kg"] = v * 10

        m_pr = re.search(r"돼지\s*소비자가.{0,30}?([\d,]{3,5})\s*원/100g", text)
        if m_pr:
            v = _to_int(m_pr.group(1))
            if v and 1500 <= v <= 6000:
                result["pork_retail_kg"] = v * 10

        m_dt = re.search(r"(\d{2})년\s*(\d{1,2})월\s*(\d{1,2})일\s*출처\s*:\s*축산물품질평가원", text)
        if m_dt:
            result["short_date"] = f"{int(m_dt.group(2)):02d}-{int(m_dt.group(3)):02d}"

        pack = {}
        m_pb = re.search(
            r"식육포장\s*가격.{0,60}?한우.{0,40}?([\d,]{5,6})\s*원/kg\s*전월\s*대비\s*([↑↓▲▼+-]?)\s*([\d.]+%)\s*([+-]?[\d,]+).{0,40}?(\d{2}년\s*\d{1,2}월\s*기준)",
            text,
        )
        if m_pb:
            sign = -1 if m_pb.group(2) in ("↓", "▼", "-") or m_pb.group(4).startswith("-") else 1
            amt = (_to_int(m_pb.group(4)) or 0) * sign
            pack["beef"] = {
                "title": "한우",
                "cut": "1등급 등심 평균",
                "price": _to_int(m_pb.group(1)),
                "unit": "원/kg",
                "changeLabel": "전월 대비",
                "changePct": m_pb.group(3),
                "changeAmt": amt,
                "baseDate": m_pb.group(5),
            }
        m_pp = re.search(
            r"식육포장\s*가격.{0,220}?돼지.{0,40}?([\d,]{5,6})\s*원/kg\s*전주\s*대비\s*([↑↓▲▼+-]?)\s*([\d.]+%)\s*([+-]?[\d,]+).{0,40}?(\d{2}년\s*\d{1,2}주차\s*기준)",
            text,
        )
        if m_pp:
            sign = -1 if m_pp.group(2) in ("↓", "▼", "-") or m_pp.group(4).startswith("-") else 1
            amt = (_to_int(m_pp.group(4)) or 0) * sign
            pack["pork"] = {
                "title": "돼지",
                "cut": "삼겹살",
                "price": _to_int(m_pp.group(1)),
                "unit": "원/kg",
                "changeLabel": "전주 대비",
                "changePct": m_pp.group(3),
                "changeAmt": amt,
                "baseDate": m_pp.group(5),
            }
        if pack:
            result["packagingPrices"] = pack

        print(f"[EKAPE HOME] parsed={result}")
    except Exception as exc:
        print(f"[EKAPE HOME WARN] {exc}")
    return result


def _first_int_ci(item, preferred_tags):
    """대소문자 무시 태그 매칭 (CTotAmt, cTotAmt 등 전국 전체 평균 태그 최우선)."""
    tag_map = {(c.tag or "").lower(): (c.text or "").strip() for c in item}
    for tag in preferred_tags:
        val = tag_map.get(tag.lower())
        if val:
            cleaned = val.replace(",", "").strip()
            if cleaned.isdigit() and int(cleaned) > 0:
                return int(cleaned)
    return None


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

    # 주의: c_1101Amt는 '제주축협' 개별 도매시장 가격! 반드시 CTotAmt(전국 전체 평균)를 최우선 사용!
    price_tags = ("CTotAmt", "cTotAmt", "totAmt", "avgAmt", "auctAmt", "cattleAmt", "pigAmt", "costAmt")
    cnt_tags = ("CTotCnt", "cTotCnt", "totCnt", "auctCnt", "cattleCnt", "pigCnt")

    weighted_sum = 0
    weighted_cnt = 0
    for item in items:
        breed_nm = (item.findtext("judgeBreedNm") or "").strip()
        if is_beef and breed_nm and "한우" not in breed_nm:
            continue
        grade_nm = (item.findtext("gradeNm") or item.findtext("skinNm") or "").strip()
        if any(bad in grade_nm for bad in ("등외", "결함", "제주")):
            continue

        p = _first_int_ci(item, price_tags)
        h = _first_int_ci(item, cnt_tags) or 0
        if p and min_valid <= p <= max_valid:
            if any(k in grade_nm for k in ("전체", "합계", "평균", "계")) or (is_beef and h >= 500):
                return {"avg_price": p, "total_heads": h if h > 0 else None}
            weight = h if h > 0 else 1
            weighted_sum += p * weight
            weighted_cnt += weight

    if weighted_cnt > 0:
        return {"avg_price": round(weighted_sum / weighted_cnt), "total_heads": weighted_cnt}

    # 디버그용: 유효값을 못 찾으면 첫 item의 태그와 값 출력
    sample = {c.tag: (c.text or "").strip() for c in items[0]}
    print(f"[API DEBUG] {endpoint} ({ymd}) no valid nationwide price. sample_keys={list(sample.keys())[:15]}")
    return None


def fetch_ekape_retail_day(api_key: str, ymd: str, judge_kind_cd: str, min_valid: int, max_valid: int):
    try:
        resp = requests.get(
            EKAPE_RETAIL_URL,
            params={"serviceKey": api_key, "startYmd": ymd, "endYmd": ymd, "judgeKindCd": judge_kind_cd},
            timeout=12,
        )
        if not resp.ok:
            return None
        root = ET.fromstring(resp.text)
        vals = []
        for item in root.findall(".//item"):
            p = _first_int_ci(item, ("retailPrice", "price", "avgPrice"))
            if p:
                if p < min_valid and min_valid <= p * 10 <= max_valid:
                    p = p * 10
                if min_valid <= p <= max_valid:
                    vals.append(p)
        return round(sum(vals) / len(vals)) if vals else None
    except Exception:
        return None


def upsert_point(series: dict, short_date: str, wholesale=None, retail=None, heads=None):
    dates = series.setdefault("dates", [])
    series.setdefault("wholesale", [None] * len(dates))
    series.setdefault("retail", [None] * len(dates))
    series.setdefault("marketHeads", [None] * len(dates))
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
            key=lambda x: x[0],
        )[-30:]
        series["dates"] = [x[0] for x in combined]
        series["wholesale"] = [x[1] for x in combined]
        series["retail"] = [x[2] for x in combined]
        series["marketHeads"] = [x[3] for x in combined]


def main():
    load_dotenv()
    now = datetime.now(KST)
    data = load_existing()
    data["updatedAt"] = now.strftime("%Y-%m-%d %H:%M KST")

    # 기존 latest.json에 남아 있던 오염 수치(제주축협 16,000원대, 돼지 3,000원대) 즉시 정리!
    sanitize_series(data["beef"], min_w=18000, max_w=42000, min_r=60000, max_r=220000)
    sanitize_series(data["pork"], min_w=4200, max_w=10000, min_r=15000, max_r=60000)

    updated_days = 0

    # 1. 축산물품질평가원 공식 메인 페이지 파싱
    home_data = scrape_ekapepia_main()
    if home_data:
        sd = home_data.get("short_date") or now.strftime("%m-%d")
        if home_data.get("beef_wholesale") or home_data.get("beef_retail_kg"):
            upsert_point(
                data["beef"], sd,
                wholesale=home_data.get("beef_wholesale"),
                retail=home_data.get("beef_retail_kg"),
            )
            updated_days += 1
        if home_data.get("pork_wholesale") or home_data.get("pork_retail_kg"):
            upsert_point(
                data["pork"], sd,
                wholesale=home_data.get("pork_wholesale"),
                retail=home_data.get("pork_retail_kg"),
            )
            updated_days += 1
        if home_data.get("packagingPrices"):
            existing_pack = data.get("packagingPrices") or {}
            existing_pack.update(home_data["packagingPrices"])
            data["packagingPrices"] = existing_pack

    # 2. 공공데이터포털 OpenAPI 보조 수집 (CTotAmt 전국 전체 평균만 추출)
    api_key = os.getenv("EKAPE_API_KEY", "").strip()
    if api_key and "여기에" not in api_key:
        for offset in range(7, -1, -1):
            target_dt = now - timedelta(days=offset)
            ymd = target_dt.strftime("%Y%m%d")
            short_date = target_dt.strftime("%m-%d")

            skip_beef_w = (home_data.get("short_date") == short_date and home_data.get("beef_wholesale"))
            skip_pork_w = (home_data.get("short_date") == short_date and home_data.get("pork_wholesale"))

            try:
                beef_auct = None if skip_beef_w else fetch_ekape_auction_day(
                    EKAPE_CATTLE_AUCT_URL, api_key, ymd,
                    {"breedCd": "1", "qgradeYn": "N", "defectIncludeYn": "N"},
                    min_valid=18000, max_valid=42000, is_beef=True,
                )
                beef_ret = fetch_ekape_retail_day(api_key, ymd, "4301", 60000, 220000)
                if beef_auct or beef_ret:
                    upsert_point(
                        data["beef"], short_date,
                        wholesale=beef_auct["avg_price"] if beef_auct else None,
                        retail=beef_ret,
                        heads=beef_auct["total_heads"] if beef_auct else None,
                    )
                    updated_days += 1
                    print(f"[한우 {short_date}] 전국경락={beef_auct['avg_price'] if beef_auct else '-'}원/kg")
            except Exception as exc:
                print(f"[WARN] Beef {ymd} error: {exc}")

            try:
                pork_auct = None
                if not skip_pork_w:
                    for _purl in EKAPE_PIG_AUCT_URLS:
                        try:
                            pork_auct = fetch_ekape_auction_day(
                                _purl, api_key, ymd, {"skinYn": "Y"},
                                min_valid=4200, max_valid=10000, is_beef=False,
                            )
                            if pork_auct:
                                break
                        except Exception:
                            continue
                pork_ret = fetch_ekape_retail_day(api_key, ymd, "4304", 15000, 60000)
                if pork_auct or pork_ret:
                    upsert_point(
                        data["pork"], short_date,
                        wholesale=pork_auct["avg_price"] if pork_auct else None,
                        retail=pork_ret,
                        heads=pork_auct["total_heads"] if pork_auct else None,
                    )
                    updated_days += 1
                    print(f"[한돈 {short_date}] 전국경락={pork_auct['avg_price'] if pork_auct else '-'}원/kg")
            except Exception as exc:
                print(f"[WARN] Pork {ymd} error: {exc}")

    # 빈 regional 키로 프론트엔드 권역별 표를 덮어쓰지 않도록 제거
    if isinstance(data.get("beef"), dict) and not data["beef"].get("regional"):
        data["beef"].pop("regional", None)

    if not data["beef"].get("dates"):
        data.pop("beef", None)
    if not data["pork"].get("dates"):
        data.pop("pork", None)

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {DATA_PATH} (updated {updated_days} entries) at {data['updatedAt']}")


if __name__ == "__main__":
    main()
