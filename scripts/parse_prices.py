"""
1시간 단위 소·돼지 매입단가(도매 경락가) · 소비자가 · 권역별 경락가 파서
- 출처: 축산물품질평가원 공공데이터포털 OpenAPI (EKAPE_API_KEY) + ekapepia.com 보조
- 핵심 수정 사항:
  1) CTotAmt/CTotCnt(전국 전체 평균)를 float-safe로 파싱 ("23524.0" 형태도 정상 처리)
  2) "결함,등외 제외" / "등외제외" / "제주제외" 요약 행을 실수로 버리지 않고 최우선 선택
  3) judgeSexNm='전체'(성별 합계) & judgeBreedNm='한우' 행 최우선 선택
  4) 권역별(수도권 CCityAmt, 중부권 CCenterAmt, 영남권 CEastAmt, 호남권 CWestAmt, 전국 CTotAmt) 자동 갱신
  5) 이전 오류 수치(한우 < 19,500원, 돼지 < 4,200원) 자동 정리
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
    """이전 파서 버그(제주축협 c_1101Amt 16,000~19,000원대, 돼지 등외 포함 등)로 오염된 수치 제거."""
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


def _first_int_ci(item, preferred_tags):
    """대소문자 무시 태그 매칭 + 소수점 문자열('23524.0') 안전 변환."""
    tag_map = {(c.tag or "").lower(): (c.text or "").strip() for c in item}
    for tag in preferred_tags:
        val = tag_map.get(tag.lower())
        n = _parse_num(val)
        if n is not None:
            return n
    return None


def _is_excluded_bad_grade(label: str) -> bool:
    """'등외제외', '결함제외', '제주제외'처럼 '제외'가 붙은 요약 행은 정상(False), 순수 '등외'/'결함'/'제주' 행만 제외(True)."""
    if not label:
        return False
    if "제외" in label:
        return False
    return any(bad in label for bad in ("등외", "결함", "제주"))


def _score_row(item, is_beef: bool, heads: int) -> int:
    """전국(결함·등외·제주 제외) 공식 대표 요약 행에 최고 점수 부여."""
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
    # 경락두수가 많은 전국 집계 행 우선
    score += min(heads // 100, 30)
    return score


def extract_cattle_regional(item) -> list:
    """auct/cattle 대표 행에서 권역별(수도권/중부권/영남권/호남권/전국 평균) 경락가·두수 추출."""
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

    # 돼지는 제주 제외 전국 평균 태그(CExJejuAmt 등)가 있으면 최우선, 그 다음 CTotAmt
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

    sample = {c.tag: (c.text or "").strip() for c in items[0]}
    print(f"[API DEBUG] {endpoint} ({ymd}) no valid price. CTotAmt={sample.get('CTotAmt')} gradeNm={sample.get('gradeNm')} breed={sample.get('judgeBreedNm')}")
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
    api_key = os.getenv("EKAPE_API_KEY", "").strip()
    if not api_key or "여기에" in api_key:
        print("[SKIP] EKAPE_API_KEY가 설정되지 않아 시세 수집을 건너뜁니다.")
        return

    data = load_existing()
    data["updatedAt"] = now.strftime("%Y-%m-%d %H:%M KST")

    # 이전 버그(제주축협 16,000~19,000원대, 돼지 등외 포함)로 오염된 기존 수치 자동 정리
    sanitize_series(data["beef"], min_w=12000, max_w=42000, min_r=60000, max_r=220000)
    sanitize_series(data["pork"], min_w=4200, max_w=10000, min_r=15000, max_r=60000)

    updated_days = 0
    latest_regional = None

    for offset in range(7, -1, -1):
        target_dt = now - timedelta(days=offset)
        ymd = target_dt.strftime("%Y%m%d")
        short_date = target_dt.strftime("%m-%d")

        try:
            beef_auct = fetch_ekape_auction_day(
                EKAPE_CATTLE_AUCT_URL, api_key, ymd,
                {"breedCd": "024001", "qgradeYn": "N", "defectIncludeYn": "N"},
                min_valid=19500, max_valid=42000, is_beef=True,
            )
            beef_ret = fetch_ekape_retail_day(api_key, ymd, "4301", 60000, 220000)
            if beef_auct or beef_ret:
                upsert_point(
                    data["beef"], short_date,
                    wholesale=beef_auct["avg_price"] if beef_auct else None,
                    retail=beef_ret,
                    heads=beef_auct["total_heads"] if beef_auct else None,
                )
                if beef_auct and beef_auct.get("regional"):
                    latest_regional = beef_auct["regional"]
                updated_days += 1
                print(f"[한우 {short_date}] 전국경락={beef_auct['avg_price'] if beef_auct else '-'}원/kg ({beef_auct['meta'] if beef_auct else ''})")
        except Exception as exc:
            print(f"[WARN] Beef {ymd} error: {exc}")

        try:
            pork_auct = None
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
                print(f"[한돈 {short_date}] 전국경락={pork_auct['avg_price'] if pork_auct else '-'}원/kg ({pork_auct['meta'] if pork_auct else ''})")
        except Exception as exc:
            print(f"[WARN] Pork {ymd} error: {exc}")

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
    print(f"Saved {DATA_PATH} (updated {updated_days} entries) at {data['updatedAt']}")


if __name__ == "__main__":
    main()
