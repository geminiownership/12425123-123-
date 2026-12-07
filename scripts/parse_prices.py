"""
1시간 단위 소·돼지 매입단가(도매 경락가) & 소매단가 파서
- 출처: 축산유통정보(축산물품질평가원) 공공데이터포털 OpenAPI 단독 사용 (EKAPE_API_KEY)
- 날짜: 당일(KST) 기준 조회 및 data/latest.json 갱신
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import xml.etree.ElementTree as ET
import requests

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "latest.json"

# 축산물품질평가원 축산유통정보 공공데이터 OpenAPI 엔드포인트
EKAPE_CATTLE_AUCT_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/cattle"
EKAPE_PIG_AUCT_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade/auct/pig"
# 축산유통정보 소비자가격(소매단가) OpenAPI (축산물품질평가원)
EKAPE_RETAIL_URL = "http://data.ekape.or.kr/openapi-data/service/user/grade/retailPrice"


def load_existing() -> dict:
    if DATA_PATH.exists():
        return json.loads(DATA_PATH.read_text(encoding="utf-8"))
    return {
        "updatedAt": "",
        "beef": {"label": "한우 (소)", "retailCutLabel": "한우 등심 1등급", "dates": [], "wholesale": [], "retail": [], "marketHeads": [], "regional": []},
        "pork": {"label": "한돈 (돼지)", "retailCutLabel": "한돈 삼겹살", "dates": [], "wholesale": [], "retail": [], "marketHeads": []},
        "rentals": [],
    }


def fetch_ekape_auction(endpoint: str, api_key: str, ymd: str):
    if not api_key:
        return None
    resp = requests.get(endpoint, params={"serviceKey": api_key, "startYmd": ymd, "endYmd": ymd}, timeout=20)
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    items = root.findall(".//item")
    prices, heads = [], []
    for item in items:
        p = item.findtext("auctAmt") or item.findtext("c_1101Amt")
        h = item.findtext("auctCnt") or item.findtext("c_1101Cnt")
        if p and p.isdigit():
            prices.append(int(p))
        if h and h.isdigit():
            heads.append(int(h))
    if not prices:
        return None
    return {"avg_price": round(sum(prices) / len(prices)), "total_heads": sum(heads) if heads else None}


def fetch_ekape_retail(api_key: str, ymd: str, judge_kind_cd: str):
    """축산유통정보 공공API 소매가격 조회 (judge_kind_cd: '4301' 한우 등심 / '4304' 돼지 삼겹살 등)"""
    if not api_key:
        return None
    resp = requests.get(
        EKAPE_RETAIL_URL,
        params={"serviceKey": api_key, "startYmd": ymd, "endYmd": ymd, "judgeKindCd": judge_kind_cd},
        timeout=20,
    )
    if not resp.ok:
        return None
    root = ET.fromstring(resp.text)
    vals = []
    for item in root.findall(".//item"):
        p = item.findtext("retailPrice") or item.findtext("price")
        if p and p.replace(",", "").isdigit():
            vals.append(int(p.replace(",", "")))
    return round(sum(vals) / len(vals)) if vals else None


def upsert_point(series: dict, short_date: str, wholesale=None, retail=None, heads=None):
    dates = series.setdefault("dates", [])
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
        series.setdefault("wholesale", []).append(wholesale)
        series.setdefault("retail", []).append(retail)
        series.setdefault("marketHeads", []).append(heads)
        for key in ("dates", "wholesale", "retail", "marketHeads"):
            series[key] = series[key][-30:]


def main():
    now = datetime.now(KST)
    ymd = now.strftime("%Y%m%d")
    short_date = now.strftime("%m-%d")
    api_key = os.getenv("EKAPE_API_KEY", "").strip()

    data = load_existing()
    data["updatedAt"] = now.strftime("%Y-%m-%d %H:%M KST")

    try:
        beef_auct = fetch_ekape_auction(EKAPE_CATTLE_AUCT_URL, api_key, ymd)
        beef_ret = fetch_ekape_retail(api_key, ymd, "4301")
        if beef_auct or beef_ret:
            upsert_point(
                data["beef"], short_date,
                wholesale=beef_auct["avg_price"] if beef_auct else None,
                retail=beef_ret,
                heads=beef_auct["total_heads"] if beef_auct else None,
            )
    except Exception as exc:
        print(f"[WARN] Beef EKAPE API error: {exc}")

    try:
        pork_auct = fetch_ekape_auction(EKAPE_PIG_AUCT_URL, api_key, ymd)
        pork_ret = fetch_ekape_retail(api_key, ymd, "4304")
        if pork_auct or pork_ret:
            upsert_point(
                data["pork"], short_date,
                wholesale=pork_auct["avg_price"] if pork_auct else None,
                retail=pork_ret,
                heads=pork_auct["total_heads"] if pork_auct else None,
            )
    except Exception as exc:
        print(f"[WARN] Pork EKAPE API error: {exc}")

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {DATA_PATH} (EKAPE public API only) at {data['updatedAt']}")


if __name__ == "__main__":
    main()
