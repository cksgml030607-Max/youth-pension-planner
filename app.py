import logging
import math
import os
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from google import genai

# ---------------------------------------------------------------------------
# 1. 환경변수 및 로깅 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("youth-pension-planner")

app = Flask(__name__)

# ---------------------------------------------------------------------------
# 2. 세법 및 상품 기준 상수 (소득세법 및 공시 구조 기반)
# ---------------------------------------------------------------------------
TAX_CREDIT_RATES = {
    "5500_below": {"label": "총급여 5,500만 원 이하 (16.5%)", "rate": 0.165},
    "5500_above": {"label": "총급여 5,500만 원 초과 (13.2%)", "rate": 0.132},
}

DEFAULT_INFLATION_RATE_PCT = 2.0  # 한국은행 물가안정목표 연 2.0%

PRODUCT_RULES = {
    "연금저축펀드": {
        "tax_deductible": True,
        "annual_deduct_limit_won": 6_000_000,
        "pension_income_tax_rate": 0.055,
        "payout_type": "확정기간형",
        "description": "납입 시 세액공제(연 600만 원 한도) + 장기 펀드/ETF 투자, 은퇴 후 지정 기간 분할 인출",
    },
    "IRP (개인형 퇴직연금)": {
        "tax_deductible": True,
        "annual_deduct_limit_won": 9_000_000,
        "pension_income_tax_rate": 0.055,
        "payout_type": "확정기간형",
        "description": "납입 시 세액공제(연금저축 합산 연 900만 원 한도) + 디폴트옵션 위험등급별 포트폴리오 운용",
    },
    "연금저축보험": {
        "tax_deductible": True,
        "annual_deduct_limit_won": 6_000_000,
        "pension_income_tax_rate": 0.055,
        "payout_type": "종신형",
        "description": "납입 시 세액공제(연 600만 원 한도) + 공시이율 적용, 기대여명 기반 종신 수령 가능",
    },
    "연금보험 (일반 저축성)": {
        "tax_deductible": False,
        "annual_deduct_limit_won": 0,
        "pension_income_tax_rate": 0.0,
        "payout_type": "종신형",
        "description": "납입 시 세액공제는 없으나 비과세 요건 충족 시 수령액 전액 비과세(0%), 종신 수령",
    },
}

RISK_PROFILE_MAP = {
    "안정형": {
        "label": "안정형 (원리금보장·공시이율 중심)",
        "irp_risk_level": "초저위험",
        "default_stock_ratio": 20,
    },
    "중립형": {
        "label": "중립형 (혼합포트폴리오·밸런스)",
        "irp_risk_level": "중위험",
        "default_stock_ratio": 50,
    },
    "공격형": {
        "label": "공격형 (TDF·주식형 펀드 중심)",
        "irp_risk_level": "고위험",
        "default_stock_ratio": 80,
    },
}

SELECTABLE_INDICES = [
    ("코스피", "KOSPI시리즈"),
    ("코스피 200", "KOSPI시리즈"),
    ("KRX 300", "KRX시리즈"),
    ("코리아 밸류업 지수", "KRX시리즈"),
    ("코스닥", "KOSDAQ시리즈"),
    ("금융", "KOSPI시리즈"),
    ("IT 서비스", "KOSDAQ시리즈"),
]

# ---------------------------------------------------------------------------
# 3. 9개 CSV 원자료 로더 및 전처리
# ---------------------------------------------------------------------------
_DATA_CACHE: dict[str, Any] = {}


def _clean_number(val: Any) -> float:
    """쉼표, 퍼센트, 원 등 문자열이 섞인 숫자를 float로 안전하게 변환합니다."""
    if pd.isna(val):
        return float("nan")
    s = str(val).replace(",", "").replace("%", "").replace("원", "").strip()
    if s in ("", "-", "nan", "None"):
        return float("nan")
    try:
        return float(s)
    except ValueError:
        return float("nan")


def load_nps_data() -> dict[str, Any]:
    """국민연금공단 노령종류별 지급현황(202507~202606).csv를 파싱합니다."""
    path = DATA_DIR / "노령종류별 지급현황(202507~202606).csv"
    df = pd.read_csv(path, encoding="cp949", header=[0, 1])

    cols = []
    last_month = ""
    for c0, c1 in df.columns:
        c0_str = str(c0)
        if not c0_str.startswith("Unnamed") and c0_str != "이체년월":
            last_month = c0_str
        cols.append((last_month if c0_str.startswith("Unnamed") else c0_str, str(c1)))
    df.columns = pd.MultiIndex.from_tuples(cols)

    type_col = df.columns[0]
    month_names = []
    for c0, _ in df.columns[1:]:
        if c0 not in month_names:
            month_names.append(c0)

    latest_month = month_names[-1]
    records = {}
    for _, row in df.iterrows():
        p_type = str(row[type_col]).strip()
        if not p_type or p_type == "nan":
            continue

        monthly_avgs = []
        latest_cnt = _clean_number(row[(latest_month, "수급자수")])
        latest_amt = _clean_number(row[(latest_month, "금액")])

        for m in month_names:
            cnt = _clean_number(row[(m, "수급자수")])
            amt = _clean_number(row[(m, "금액")])
            if not math.isnan(cnt) and not math.isnan(amt) and cnt > 0:
                monthly_avgs.append(amt / cnt)

        latest_per_person = (latest_amt / latest_cnt) if (latest_cnt > 0 and not math.isnan(latest_amt)) else 0.0
        avg_12m_per_person = float(np.mean(monthly_avgs)) if monthly_avgs else latest_per_person

        records[p_type] = {
            "type": p_type,
            "latest_month": latest_month,
            "latest_recipients": int(latest_cnt) if not math.isnan(latest_cnt) else 0,
            "latest_total_amount": float(latest_amt) if not math.isnan(latest_amt) else 0.0,
            "latest_monthly_avg_won": round(latest_per_person),
            "avg_12m_monthly_won": round(avg_12m_per_person),
        }

    return {
        "period": f"{month_names[0]} ~ {latest_month}",
        "latest_month": latest_month,
        "types": list(records.keys()),
        "records": records,
    }


def load_life_expectancy_data() -> dict[str, Any]:
    """통계청 생명표(101_DT_1B42_Y_20261201144746.csv)에서 연령·성별 기대여명을 파싱합니다."""
    path = DATA_DIR / "101_DT_1B42_Y_20261201144746.csv"
    df = pd.read_csv(path, encoding="utf-8-sig")
    latest_col = "2024 년"

    table: dict[int, dict[str, float]] = {}
    sub = df[df["항목"].str.contains("기대여명", na=False)]
    for _, row in sub.iterrows():
        age_str = str(row["연령별"]).replace("세", "").replace("이상", "").strip()
        try:
            age = int(age_str)
        except ValueError:
            continue
        item = str(row["항목"])
        val = _clean_number(row[latest_col])
        if math.isnan(val):
            continue
        table.setdefault(age, {})
        if "전체" in item:
            table[age]["전체"] = round(val, 2)
        elif "남자" in item:
            table[age]["남자"] = round(val, 2)
        elif "여자" in item:
            table[age]["여자"] = round(val, 2)

    return {"reference_year": "2024년", "table": table}


def load_pension_savings_data() -> dict[str, Any]:
    """금융감독원 연금저축_비교공시.csv에서 권역별 장기 수익률·수수료 및 상위 회사 TOP 5를 추출합니다."""
    path = DATA_DIR / "연금저축_비교공시.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", skiprows=6, header=[0, 1])

    clean_df = pd.DataFrame({
        "company": df.iloc[:, 0].astype(str).str.strip(),
        "reserves_million": df.iloc[:, 1].apply(_clean_number),
        "ret_25q3": pd.to_numeric(df.iloc[:, 2], errors="coerce"),
        "ret_24": pd.to_numeric(df.iloc[:, 4], errors="coerce"),
        "fee_24": pd.to_numeric(df.iloc[:, 5], errors="coerce"),
        "ret_3y": pd.to_numeric(df.iloc[:, 6], errors="coerce"),
        "ret_5y": pd.to_numeric(df.iloc[:, 7], errors="coerce"),
        "ret_7y": pd.to_numeric(df.iloc[:, 8], errors="coerce"),
        "ret_10y": pd.to_numeric(df.iloc[:, 9], errors="coerce"),
        "fee_3y": pd.to_numeric(df.iloc[:, 10], errors="coerce"),
        "fee_5y": pd.to_numeric(df.iloc[:, 11], errors="coerce"),
        "fee_7y": pd.to_numeric(df.iloc[:, 12], errors="coerce"),
        "fee_10y": pd.to_numeric(df.iloc[:, 13], errors="coerce"),
    })

    is_ins = clean_df["company"].str.contains("보험|생명|화재", na=False)
    is_fund = clean_df["company"].str.contains("자산운용|투자|증권", na=False)

    def _top_list(sub_df: pd.DataFrame, n: int = 5) -> list[dict[str, Any]]:
        valid = sub_df.dropna(subset=["ret_5y"]).sort_values("ret_5y", ascending=False).head(n)
        rows = []
        for _, r in valid.iterrows():
            rows.append({
                "company": r["company"],
                "reserves_eok": round(r["reserves_million"] / 100.0, 1) if pd.notna(r["reserves_million"]) else 0.0,
                "ret_25q3": round(float(r["ret_25q3"]), 2) if pd.notna(r["ret_25q3"]) else None,
                "ret_5y": round(float(r["ret_5y"]), 2),
                "ret_10y": round(float(r["ret_10y"]), 2) if pd.notna(r["ret_10y"]) else None,
                "fee_5y": round(float(r["fee_5y"]), 2) if pd.notna(r["fee_5y"]) else 0.0,
            })
        return rows

    sector_comparison = {
        "horizons": ["3년", "5년", "7년", "10년"],
        "fund_returns": [
            round(float(clean_df.loc[is_fund, "ret_3y"].mean()), 2),
            round(float(clean_df.loc[is_fund, "ret_5y"].mean()), 2),
            round(float(clean_df.loc[is_fund, "ret_7y"].mean()), 2),
            round(float(clean_df.loc[is_fund, "ret_10y"].mean()), 2),
        ],
        "ins_returns": [
            round(float(clean_df.loc[is_ins, "ret_3y"].mean()), 2),
            round(float(clean_df.loc[is_ins, "ret_5y"].mean()), 2),
            round(float(clean_df.loc[is_ins, "ret_7y"].mean()), 2),
            round(float(clean_df.loc[is_ins, "ret_10y"].mean()), 2),
        ],
        "fund_fees": [
            round(float(clean_df.loc[is_fund, "fee_3y"].mean()), 2),
            round(float(clean_df.loc[is_fund, "fee_5y"].mean()), 2),
            round(float(clean_df.loc[is_fund, "fee_7y"].mean()), 2),
            round(float(clean_df.loc[is_fund, "fee_10y"].mean()), 2),
        ],
        "ins_fees": [
            round(float(clean_df.loc[is_ins, "fee_3y"].mean()), 2),
            round(float(clean_df.loc[is_ins, "fee_5y"].mean()), 2),
            round(float(clean_df.loc[is_ins, "fee_7y"].mean()), 2),
            round(float(clean_df.loc[is_ins, "fee_10y"].mean()), 2),
        ],
    }

    return {
        "row_count": len(df),
        "fund_avg_return_5y": sector_comparison["fund_returns"][1],
        "fund_avg_fee_5y": sector_comparison["fund_fees"][1],
        "fund_avg_return_10y": sector_comparison["fund_returns"][3],
        "fund_avg_fee_10y": sector_comparison["fund_fees"][3],
        "ins_avg_return_5y": sector_comparison["ins_returns"][1],
        "ins_avg_fee_5y": sector_comparison["ins_fees"][1],
        "sector_comparison": sector_comparison,
        "top_funds": _top_list(clean_df[is_fund], 5),
        "top_insurers": _top_list(clean_df[is_ins], 5),
    }


def load_insurance_product_data() -> dict[str, Any]:
    """연금저축보험_상품비교_20261201152717593.csv에서 공시이율, 경과기간별 환급률 곡선, 상품 목록을 추출합니다."""
    path = DATA_DIR / "연금저축보험_상품비교_20261201152717593.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", header=None)

    df_clean = pd.DataFrame({
        "company": df.iloc[:, 0].astype(str).str.strip(),
        "product": df.iloc[:, 1].astype(str).str.strip(),
        "years": pd.to_numeric(df.iloc[:, 2], errors="coerce"),
        "refund_rate": df.iloc[:, 5].apply(_clean_number),
        "declared_rate": df.iloc[:, 11].apply(_clean_number),
        "fee_note": df.iloc[:, 12].astype(str).str.strip(),
    })

    rates = df_clean["declared_rate"].dropna()

    # 경과기간별(1, 3, 5, 7, 10, 15, 20, 30년) 평균 해약환급률 곡선
    periods = [1, 3, 5, 7, 10, 15, 20, 30]
    refund_curve = []
    for yr in periods:
        sub_r = df_clean.loc[df_clean["years"] == yr, "refund_rate"].dropna()
        if len(sub_r):
            refund_curve.append({"years": yr, "avg_refund_rate": round(float(sub_r.mean()), 2)})

    # 개별 상품 요약 (공시이율 + 1년/10년/15년 환급률)
    products_list = []
    for (comp, prod), grp in df_clean.groupby(["company", "product"], sort=False):
        rate_val = grp["declared_rate"].dropna()
        if not len(rate_val):
            continue
        r1 = grp.loc[grp["years"] == 1, "refund_rate"].dropna()
        r10 = grp.loc[grp["years"] == 10, "refund_rate"].dropna()
        r15 = grp.loc[grp["years"] == 15, "refund_rate"].dropna()
        products_list.append({
            "company": comp,
            "product": prod,
            "declared_rate": round(float(rate_val.iloc[0]), 2),
            "refund_1y": round(float(r1.iloc[0]), 2) if len(r1) else None,
            "refund_10y": round(float(r10.iloc[0]), 2) if len(r10) else None,
            "refund_15y": round(float(r15.iloc[0]), 2) if len(r15) else None,
            "fee_note": str(grp["fee_note"].iloc[0])[:60],
        })

    products_list.sort(key=lambda x: (x["declared_rate"], x["refund_10y"] or 0), reverse=True)

    return {
        "row_count": len(df),
        "product_count": len(products_list),
        "avg_declared_rate": round(float(rates.mean()), 2),
        "min_declared_rate": round(float(rates.min()), 2),
        "max_declared_rate": round(float(rates.max()), 2),
        "estimated_expense_drag": 0.55,
        "refund_curve": refund_curve,
        "top_products": products_list[:10],
        "all_products_list": products_list,
        "all_products_map": {p["product"]: p for p in products_list},
    }


def load_irp_default_option_data() -> dict[str, Any]:
    """퇴직연금_디폴트옵션_비교공시.csv에서 위험등급별 통계와 실제 TOP 5 상품 목록을 추출합니다."""
    path = DATA_DIR / "퇴직연금_디폴트옵션_비교공시.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", skiprows=6, header=[0, 1])

    clean_df = pd.DataFrame({
        "product": df.iloc[:, 0].astype(str).str.strip(),
        "provider": df.iloc[:, 1].astype(str).str.strip(),
        "principal_guaranteed": df.iloc[:, 2].astype(str).str.strip(),
        "product_type": df.iloc[:, 3].astype(str).str.strip(),
        "risk_level": df.iloc[:, 4].astype(str).str.strip(),
        "ret_1y": pd.to_numeric(df.iloc[:, 11], errors="coerce"),
        "ret_3y_cum": pd.to_numeric(df.iloc[:, 12], errors="coerce"),
        "fee": pd.to_numeric(df.iloc[:, 13], errors="coerce"),
    })

    by_risk: dict[str, dict[str, Any]] = {}
    top_by_risk: dict[str, list[dict[str, Any]]] = {}
    all_products_map: dict[str, dict[str, Any]] = {}
    all_products_list: list[dict[str, Any]] = []

    for level in ["초저위험", "저위험", "중위험", "고위험"]:
        sub = clean_df[clean_df["risk_level"] == level].copy()
        y1 = sub["ret_1y"].dropna()
        y3_cum = sub["ret_3y_cum"].dropna()
        fee = sub["fee"].dropna()

        y1_mean = float(y1.mean()) if len(y1) else 0.0
        y3_cum_mean = float(y3_cum.mean()) if len(y3_cum) else 0.0
        y3_ann = ((1.0 + y3_cum_mean / 100.0) ** (1.0 / 3.0) - 1.0) * 100.0 if y3_cum_mean > -100 else 0.0
        fee_mean = float(fee.mean()) if len(fee) else 0.0

        by_risk[level] = {
            "count": int(len(sub)),
            "return_1y": round(y1_mean, 2),
            "return_3y_cum": round(y3_cum_mean, 2),
            "return_3y_ann": round(y3_ann, 2),
            "fee": round(fee_mean, 2),
        }

        # 3년 수익률 기준 정렬 (없으면 1년 수익률)
        sub["sort_key"] = sub["ret_3y_cum"].fillna(sub["ret_1y"])
        sorted_sub = sub.dropna(subset=["sort_key"]).sort_values("sort_key", ascending=False)

        level_items = []
        for _, r in sorted_sub.iterrows():
            r3_cum = float(r["ret_3y_cum"]) if pd.notna(r["ret_3y_cum"]) else None
            r3_ann = (((1.0 + r3_cum / 100.0) ** (1.0 / 3.0) - 1.0) * 100.0) if (r3_cum is not None and r3_cum > -100) else None
            item = {
                "product": r["product"],
                "provider": r["provider"],
                "principal_guaranteed": r["principal_guaranteed"],
                "product_type": r["product_type"],
                "risk_level": level,
                "ret_1y": round(float(r["ret_1y"]), 2) if pd.notna(r["ret_1y"]) else None,
                "ret_3y_cum": round(r3_cum, 2) if r3_cum is not None else None,
                "ret_3y_ann": round(r3_ann, 2) if r3_ann is not None else round(float(r["ret_1y"]), 2),
                "fee": round(float(r["fee"]), 2) if pd.notna(r["fee"]) else 0.0,
            }
            level_items.append(item)
            all_products_map[item["product"]] = item
            all_products_list.append(item)

        top_by_risk[level] = level_items[:10]

    return {
        "row_count": len(all_products_list),
        "by_risk": by_risk,
        "top_by_risk": top_by_risk,
        "all_products_list": all_products_list,
        "all_products_map": all_products_map,
    }


def load_fund_product_data() -> dict[str, Any]:
    """연금저축펀드_상품비교_공시.csv에서 개별 펀드·ETF 공시 상품 목록(2,980여 건)을 파싱합니다."""
    path = DATA_DIR / "연금저축펀드_상품비교_공시.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", skiprows=6, header=[0, 1])

    # 금감원 공시 CSV는 1열 헤더가 '자산운용사'로 표기되지만 실제 값은 상품명, 2열이 운용사명임
    clean_df = pd.DataFrame({
        "product": df.iloc[:, 0].astype(str).str.strip(),
        "company": df.iloc[:, 1].astype(str).str.strip(),
        "fund_type": df.iloc[:, 2].astype(str).str.strip(),
        "risk_grade": df.iloc[:, 3].astype(str).str.strip(),
        "setup_date": df.iloc[:, 4].astype(str).str.strip(),
        "sales_status": df.iloc[:, 5].astype(str).str.strip(),
        "aum_million": df.iloc[:, 6].apply(_clean_number),
        "ret_1y": df.iloc[:, 7].apply(_clean_number),
        "ret_3y": df.iloc[:, 8].apply(_clean_number),
        "ret_5y": df.iloc[:, 9].apply(_clean_number),
        "ret_10y": df.iloc[:, 11].apply(_clean_number),
        "fee": df.iloc[:, 13].apply(_clean_number),
    })

    valid = clean_df[
        (clean_df["product"] != "")
        & (clean_df["product"] != "nan")
        & (clean_df["sales_status"] == "판매")
    ].copy()
    valid["sort_key"] = valid["ret_5y"].fillna(valid["ret_3y"]).fillna(valid["ret_1y"])
    valid = valid.dropna(subset=["sort_key"]).sort_values(["ret_5y", "ret_3y", "ret_1y"], ascending=False, na_position="last")

    products_list: list[dict[str, Any]] = []
    for _, r in valid.iterrows():
        r1 = round(float(r["ret_1y"]), 2) if pd.notna(r["ret_1y"]) else None
        r3 = round(float(r["ret_3y"]), 2) if pd.notna(r["ret_3y"]) else None
        r5 = round(float(r["ret_5y"]), 2) if pd.notna(r["ret_5y"]) else None
        r10 = round(float(r["ret_10y"]), 2) if pd.notna(r["ret_10y"]) else None
        if r5 is not None:
            applied_ret, ret_basis = r5, "5년 연평균"
        elif r3 is not None:
            applied_ret, ret_basis = r3, "3년 연평균"
        else:
            applied_ret, ret_basis = r1, "1년 수익률"

        aum_eok = round(float(r["aum_million"]) / 100.0, 1) if pd.notna(r["aum_million"]) else 0.0
        rg = str(r["risk_grade"]).replace(".0", "")
        products_list.append({
            "product": r["product"],
            "company": r["company"],
            "fund_type": r["fund_type"],
            "risk_grade": f"{rg}등급" if rg.isdigit() else rg,
            "aum_eok": aum_eok,
            "ret_1y": r1,
            "ret_3y": r3,
            "ret_5y": r5,
            "ret_10y": r10,
            "fee": round(float(r["fee"]), 2) if pd.notna(r["fee"]) else 0.0,
            "applied_return_pct": applied_ret,
            "ret_basis": ret_basis,
        })

    return {
        "product_count": len(products_list),
        "top_products": products_list[:10],
        "all_products_list": products_list,
        "all_products_map": {p["product"]: p for p in products_list},
    }


def load_market_index_data() -> dict[str, Any]:
    """KRX/KOSPI 4개 지수 CSV에서 선택 가능한 7개 대표/섹터 지수의 1년 추이, 수익률, 변동성, MDD를 계산합니다."""
    idx_df = pd.read_csv(
        DATA_DIR / "stock_market_index_20251201_20261130.csv",
        encoding="utf-8-sig",
        usecols=["기준일자", "지수명", "지수분류명", "종가", "등락률"],
    )
    kospi_df = pd.read_csv(DATA_DIR / "KOSPI_전체지수_시세.csv", encoding="cp949")
    krx_chg_df = pd.read_csv(DATA_DIR / "KRX_전체지수_등락률.csv", encoding="cp949")
    krx_quote_df = pd.read_csv(DATA_DIR / "KRX_전체지수_시세.csv", encoding="cp949")

    benchmarks = {}
    for name, cat in SELECTABLE_INDICES:
        sub = idx_df[(idx_df["지수명"] == name) & (idx_df["지수분류명"] == cat)].sort_values("기준일자").copy()
        sub["close_num"] = sub["종가"].apply(_clean_number)
        sub["ret_num"] = pd.to_numeric(sub["등락률"], errors="coerce")
        sub = sub.dropna(subset=["close_num", "ret_num"])

        if len(sub) > 10:
            daily_ret = sub["ret_num"]
            closes = sub["close_num"]
            ann_ret = ((1.0 + daily_ret / 100.0).prod() ** (252.0 / len(daily_ret)) - 1.0) * 100.0
            ann_vol = float(daily_ret.std() * np.sqrt(252.0))
            rolling_max = closes.cummax()
            mdd = float(((closes - rolling_max) / rolling_max).min() * 100.0)

            # 차트용 5일 간격 샘플링 (마지막 일자 포함)
            sampled = sub.iloc[::5]
            if sampled.iloc[-1]["기준일자"] != sub.iloc[-1]["기준일자"]:
                sampled = pd.concat([sampled, sub.iloc[[-1]]])

            dates = [f"{str(d)[:4]}-{str(d)[4:6]}-{str(d)[6:8]}" for d in sampled["기준일자"]]
            close_series = [round(float(c), 2) for c in sampled["close_num"]]
            first_close = round(float(closes.iloc[0]), 2)
            last_close = round(float(closes.iloc[-1]), 2)
        else:
            ann_ret, ann_vol, mdd = 7.0, 18.0, -15.0
            dates, close_series = [], []
            first_close, last_close = 0.0, 0.0

        benchmarks[name] = {
            "name": name,
            "category": cat,
            "trading_days": int(len(sub)),
            "first_close": first_close,
            "last_close": last_close,
            "ann_return_1y": round(float(ann_ret), 2),
            "ann_vol_1y": round(ann_vol, 2),
            "mdd_1y": round(mdd, 2),
            "dates": dates,
            "closes": close_series,
        }

    krx300_row = krx_chg_df[krx_chg_df["지수명"] == "KRX 300"]
    krx300_period_chg = round(_clean_number(krx300_row.iloc[0]["등락률"]), 2) if len(krx300_row) else 0.0

    return {
        "stock_index_rows": len(idx_df),
        "kospi_quote_count": len(kospi_df),
        "krx_quote_count": len(krx_quote_df),
        "krx300_period_change": krx300_period_chg,
        "selectable_names": [name for name, _ in SELECTABLE_INDICES],
        "benchmarks": benchmarks,
    }


def get_datasets() -> dict[str, Any]:
    """10개 CSV 데이터를 한 번만 로드해 메모리에 캐시합니다."""
    if not _DATA_CACHE:
        logger.info("10개 원자료 CSV 파일 로딩 시작...")
        _DATA_CACHE["nps"] = load_nps_data()
        _DATA_CACHE["life"] = load_life_expectancy_data()
        _DATA_CACHE["pension_savings"] = load_pension_savings_data()
        _DATA_CACHE["insurance"] = load_insurance_product_data()
        _DATA_CACHE["irp"] = load_irp_default_option_data()
        _DATA_CACHE["fund_products"] = load_fund_product_data()
        _DATA_CACHE["market"] = load_market_index_data()
        logger.info("10개 원자료 CSV 파일 로딩 완료.")
    return _DATA_CACHE


# ---------------------------------------------------------------------------
# 4. 복리 적립·역산·인출(확정기간형 vs 종신형) 재무 계산 헬퍼
# ---------------------------------------------------------------------------
def fv_monthly(monthly_payment: float, annual_rate: float, years: int) -> float:
    months = years * 12
    if months <= 0:
        return 0.0
    r_m = annual_rate / 12.0
    if abs(r_m) < 1e-9:
        return monthly_payment * months
    return monthly_payment * (((1.0 + r_m) ** months - 1.0) / r_m) * (1.0 + r_m)


def required_monthly_payment(target_fv: float, annual_rate: float, years: int) -> float:
    if target_fv <= 0 or years <= 0:
        return 0.0
    months = years * 12
    r_m = annual_rate / 12.0
    if abs(r_m) < 1e-9:
        return target_fv / months
    factor = (((1.0 + r_m) ** months - 1.0) / r_m) * (1.0 + r_m)
    return target_fv / factor


def monthly_annuity_payout(lump_sum: float, post_retire_rate: float, payout_years: float) -> float:
    months = max(1, int(round(payout_years * 12)))
    if lump_sum <= 0:
        return 0.0
    r_m = post_retire_rate / 12.0
    if abs(r_m) < 1e-9:
        return lump_sum / months
    return lump_sum * (r_m / (1.0 - (1.0 + r_m) ** (-months)))


def get_expected_net_rates(
    datasets: dict[str, Any],
    risk_profile: str,
    stock_ratio: int,
    selected_irp_product: str = "",
    selected_fund_product: str = "",
    selected_ins_product: str = "",
) -> dict[str, Any]:
    """원자료 CSV 공시 데이터·선택 상품·투자 성향을 매칭해 4대 상품 순수익률을 산출합니다."""
    ps = datasets["pension_savings"]
    ins = datasets["insurance"]
    irp_data = datasets["irp"]
    fund_data = datasets["fund_products"]

    long_term_stock_ret = 0.075
    long_term_bond_ret = 0.032
    alloc_gross_ret = (stock_ratio / 100.0) * long_term_stock_ret + ((100 - stock_ratio) / 100.0) * long_term_bond_ret

    # 1) 연금저축펀드: 특정 펀드/ETF 선택 시 해당 상품 실측 수치, 미선택 시 자산배분·성향 기준
    fund_map = fund_data["all_products_map"]
    if selected_fund_product and selected_fund_product in fund_map:
        f_info = fund_map[selected_fund_product]
        fund_gross_raw = f_info["applied_return_pct"] / 100.0
        fund_gross = min(0.105, max(0.020, fund_gross_raw))
        fund_fee = f_info["fee"] / 100.0
        fund_note = (
            f"선택 상품 [{selected_fund_product}] 실측 {f_info['ret_basis']}"
            f"({f_info['applied_return_pct']}%, 장기상한 10.5%) - 연평균 수수료({f_info['fee']}%)"
        )
    else:
        fund_fee = ps["fund_avg_fee_5y"] / 100.0
        if risk_profile == "안정형":
            fund_gross = max(0.038, alloc_gross_ret)
        elif risk_profile == "중립형":
            fund_gross = max(0.055, alloc_gross_ret)
        else:
            fund_gross = max(0.072, alloc_gross_ret)
        fund_note = f"자산배분(주식 {stock_ratio}%:채권 {100-stock_ratio}%) 및 공시 펀드 평균 수수료({ps['fund_avg_fee_5y']}%) 반영"
    fund_net = max(0.015, fund_gross - fund_fee)

    # 2) IRP: 특정 상품 선택 시 해당 상품 실측 수치, 미선택 시 성향별 평균
    irp_map = irp_data["all_products_map"]
    if selected_irp_product and selected_irp_product in irp_map:
        p_info = irp_map[selected_irp_product]
        irp_gross_raw = p_info["ret_3y_ann"] / 100.0
        irp_gross = min(0.095, max(0.025, irp_gross_raw))
        irp_fee = p_info["fee"] / 100.0
        irp_note = f"선택 상품 [{selected_irp_product}] 실측 3년 연환산({p_info['ret_3y_ann']}%, 장기상한 9.5%) - 합성총보수({p_info['fee']}%)"
    else:
        irp_level = RISK_PROFILE_MAP[risk_profile]["irp_risk_level"]
        irp_info = irp_data["by_risk"][irp_level]
        irp_gross_raw = irp_info["return_3y_ann"] / 100.0
        irp_gross = min(0.085, max(0.025, irp_gross_raw))
        irp_fee = irp_info["fee"] / 100.0
        irp_note = f"디폴트옵션 '{irp_level}' 공시 3년 연환산({irp_info['return_3y_ann']}%, 장기상한 8.5%) - 합성총보수({irp_info['fee']}%)"
    irp_net = max(0.015, irp_gross - irp_fee)

    # 3) 연금저축보험 & 4) 일반 연금보험: 특정 상품 선택 시 해당 공시이율 적용
    ins_map = ins["all_products_map"]
    if selected_ins_product and selected_ins_product in ins_map:
        ins_item = ins_map[selected_ins_product]
        ins_declared = ins_item["declared_rate"] / 100.0
        ins_note_prefix = f"선택 상품 [{selected_ins_product}] 공시이율({ins_item['declared_rate']}%)"
    else:
        ins_declared = ins["avg_declared_rate"] / 100.0
        ins_note_prefix = f"금감원 상품비교 공시이율 평균({ins['avg_declared_rate']}%)"

    ins_fee = ps["ins_avg_fee_5y"] / 100.0
    sav_ins_net = max(0.012, ins_declared - (ins_fee * 0.5))
    gen_ins_net = max(0.012, ins_declared - (ins["estimated_expense_drag"] / 100.0))

    return {
        "연금저축펀드": {
            "gross_pct": round(fund_gross * 100, 2),
            "fee_pct": round(fund_fee * 100, 2),
            "net_pct": round(fund_net * 100, 2),
            "source_note": fund_note,
        },
        "IRP (개인형 퇴직연금)": {
            "gross_pct": round(irp_gross * 100, 2),
            "fee_pct": round(irp_fee * 100, 2),
            "net_pct": round(irp_net * 100, 2),
            "source_note": irp_note,
        },
        "연금저축보험": {
            "gross_pct": round(ins_declared * 100, 2),
            "fee_pct": round((ins_fee * 0.5) * 100, 2),
            "net_pct": round(sav_ins_net * 100, 2),
            "source_note": f"{ins_note_prefix} 및 보험권 수수료 반영",
        },
        "연금보험 (일반 저축성)": {
            "gross_pct": round(ins_declared * 100, 2),
            "fee_pct": round(ins["estimated_expense_drag"], 2),
            "net_pct": round(gen_ins_net * 100, 2),
            "source_note": f"{ins_note_prefix} - 사업비율({ins['estimated_expense_drag']}%) 반영 (비과세)",
        },
    }


def run_simulation(payload: dict[str, Any]) -> dict[str, Any]:
    """사용자 입력과 9개 CSV 원자료를 결합해 전체 시뮬레이션 및 추천 상품·지수 분석을 산출합니다."""
    datasets = get_datasets()

    current_age = int(payload["current_age"])
    retire_age = int(payload["retire_age"])
    gender = payload["gender"]
    pension_type = payload["pension_type"]
    target_monthly_man = float(payload["target_monthly_expense"])
    salary_bracket = payload["salary_bracket"]
    inflation_pct = float(payload.get("inflation_rate", DEFAULT_INFLATION_RATE_PCT))
    risk_profile = payload["risk_profile"]
    stock_ratio = int(payload["stock_ratio"])
    payout_years_fixed = int(payload["payout_years"])
    selected_index = payload.get("selected_index", "코스피")
    selected_irp_product = payload.get("selected_irp_product", "")
    selected_fund_product = payload.get("selected_fund_product", "")
    selected_ins_product = payload.get("selected_ins_product", "")

    years_to_retire = retire_age - current_age
    inflation_rate = inflation_pct / 100.0
    target_monthly_today_won = target_monthly_man * 10_000

    # 1) 국민연금 원자료 수령액
    nps_rec = datasets["nps"]["records"][pension_type]
    nps_monthly_won = nps_rec["latest_monthly_avg_won"]
    nps_coverage_pct = min(100.0, (nps_monthly_won / target_monthly_today_won) * 100.0) if target_monthly_today_won > 0 else 0.0
    monthly_gap_today_won = max(0.0, target_monthly_today_won - nps_monthly_won)

    # 2) 기대여명 (생명표 CSV)
    life_table = datasets["life"]["table"]
    lookup_age = min(max(retire_age, min(life_table.keys())), max(life_table.keys()))
    life_expectancy_years = life_table[lookup_age].get(gender, life_table[lookup_age]["전체"])
    total_gap_today_won = monthly_gap_today_won * 12.0 * life_expectancy_years

    # 3) 물가상승률 반영 은퇴 시점 필요 월 부족분 및 목표 목돈
    inflation_factor = (1.0 + inflation_rate) ** years_to_retire
    monthly_gap_nominal_won = monthly_gap_today_won * inflation_factor
    post_retire_rate = 0.025
    r_m_post = post_retire_rate / 12.0
    total_payout_months = max(1, int(round(life_expectancy_years * 12)))
    if monthly_gap_nominal_won > 0:
        target_lump_sum_nominal_won = monthly_gap_nominal_won * (1.0 - (1.0 + r_m_post) ** (-total_payout_months)) / r_m_post
    else:
        target_lump_sum_nominal_won = 0.0

    # 4) 4대 상품별 시뮬레이션
    tax_credit_rate = TAX_CREDIT_RATES[salary_bracket]["rate"]
    net_rates = get_expected_net_rates(
        datasets, risk_profile, stock_ratio, selected_irp_product, selected_fund_product, selected_ins_product
    )

    scenario_amounts_man = [10, 30, 50]
    products_result = []

    for prod_name, rule in PRODUCT_RULES.items():
        rate_info = net_rates[prod_name]
        net_r = rate_info["net_pct"] / 100.0
        payout_period = payout_years_fixed if rule["payout_type"] == "확정기간형" else life_expectancy_years

        tax_factor = 1.0 - rule["pension_income_tax_rate"]
        gross_target_lump = target_lump_sum_nominal_won / tax_factor if tax_factor > 0 else target_lump_sum_nominal_won
        req_monthly_won = required_monthly_payment(gross_target_lump, net_r, years_to_retire)

        scenarios = {}
        for amt_man in scenario_amounts_man:
            amt_won = amt_man * 10_000
            accum_nominal = fv_monthly(amt_won, net_r, years_to_retire)
            accum_real = accum_nominal / inflation_factor

            if rule["tax_deductible"]:
                eligible_annual = min(amt_won * 12, rule["annual_deduct_limit_won"])
                annual_tax_refund = eligible_annual * tax_credit_rate
            else:
                annual_tax_refund = 0.0

            gross_monthly_nominal = monthly_annuity_payout(accum_nominal, post_retire_rate, payout_period)
            net_monthly_nominal = gross_monthly_nominal * (1.0 - rule["pension_income_tax_rate"])
            net_monthly_real = net_monthly_nominal / inflation_factor

            total_monthly_real = nps_monthly_won + net_monthly_real
            coverage_with_private = min(150.0, (total_monthly_real / target_monthly_today_won) * 100.0) if target_monthly_today_won > 0 else 0.0

            scenarios[str(amt_man)] = {
                "monthly_contribution_won": amt_won,
                "accumulated_nominal_won": round(accum_nominal),
                "accumulated_real_won": round(accum_real),
                "annual_tax_refund_won": round(annual_tax_refund),
                "gross_monthly_nominal_won": round(gross_monthly_nominal),
                "net_monthly_nominal_won": round(net_monthly_nominal),
                "net_monthly_real_won": round(net_monthly_real),
                "total_monthly_real_won": round(total_monthly_real),
                "total_coverage_pct": round(coverage_with_private, 1),
            }

        products_result.append({
            "name": prod_name,
            "payout_type": rule["payout_type"],
            "payout_years": round(payout_period, 1),
            "tax_deductible": rule["tax_deductible"],
            "pension_income_tax_pct": round(rule["pension_income_tax_rate"] * 100, 1),
            "gross_return_pct": rate_info["gross_pct"],
            "fee_pct": rate_info["fee_pct"],
            "net_return_pct": rate_info["net_pct"],
            "source_note": rate_info["source_note"],
            "description": rule["description"],
            "required_monthly_won": round(req_monthly_won),
            "scenarios": scenarios,
        })

    # 5) 선택한 KRX/KOSPI 지수 실측 데이터 및 자산배분 변동성 밴드
    idx_bench = datasets["market"]["benchmarks"].get(selected_index) or datasets["market"]["benchmarks"]["코스피"]
    # 선택한 지수의 실측 변동성을 장기(20~35년) 스케일로 정규화(최소 12% ~ 최대 24%)해 현실적인 장기 밴드 구성
    stock_vol_lt = min(0.24, max(0.12, (idx_bench["ann_vol_1y"] / 100.0) * 0.35))
    bond_vol_lt = 0.04
    port_vol = math.sqrt(((stock_ratio / 100.0) * stock_vol_lt) ** 2 + (((100 - stock_ratio) / 100.0) * bond_vol_lt) ** 2)
    base_rate = (stock_ratio / 100.0) * 0.075 + ((100 - stock_ratio) / 100.0) * 0.032 - 0.008
    horizon_se = port_vol / math.sqrt(max(1, years_to_retire))
    rate_conservative = max(0.01, base_rate - horizon_se)
    rate_optimistic = min(0.12, base_rate + horizon_se)

    sample_contrib = 300_000
    alloc_band = {
        "selected_index": idx_bench["name"],
        "index_category": idx_bench["category"],
        "index_1y_return_pct": idx_bench["ann_return_1y"],
        "index_1y_vol_pct": idx_bench["ann_vol_1y"],
        "index_mdd_1y_pct": idx_bench["mdd_1y"],
        "index_last_close": idx_bench["last_close"],
        "index_dates": idx_bench["dates"],
        "index_closes": idx_bench["closes"],
        "stock_ratio": stock_ratio,
        "bond_ratio": 100 - stock_ratio,
        "expected_net_pct": round(base_rate * 100, 2),
        "portfolio_vol_pct": round(port_vol * 100, 2),
        "conservative_rate_pct": round(rate_conservative * 100, 2),
        "optimistic_rate_pct": round(rate_optimistic * 100, 2),
        "accum_30m_conservative_real": round(fv_monthly(sample_contrib, rate_conservative, years_to_retire) / inflation_factor),
        "accum_30m_base_real": round(fv_monthly(sample_contrib, base_rate, years_to_retire) / inflation_factor),
        "accum_30m_optimistic_real": round(fv_monthly(sample_contrib, rate_optimistic, years_to_retire) / inflation_factor),
    }

    # 6) 실제 금융상품·회사·보험 환급률 상세 데이터 반환
    irp_risk_level = RISK_PROFILE_MAP[risk_profile]["irp_risk_level"]
    market_insights = {
        "irp_risk_level": irp_risk_level,
        "selected_irp_product": selected_irp_product,
        "selected_fund_product": selected_fund_product,
        "selected_ins_product": selected_ins_product,
        "top_irp_products": datasets["irp"]["top_by_risk"].get(irp_risk_level, []),
        "top_fund_products": datasets["fund_products"]["top_products"],
        "top_fund_companies": datasets["pension_savings"]["top_funds"],
        "top_ins_companies": datasets["pension_savings"]["top_insurers"],
        "sector_comparison": datasets["pension_savings"]["sector_comparison"],
        "insurance_refund_curve": datasets["insurance"]["refund_curve"],
        "top_insurance_products": datasets["insurance"]["top_products"],
        "counts": {
            "irp": datasets["irp"]["row_count"],
            "fund": datasets["fund_products"]["product_count"],
            "ins": datasets["insurance"]["product_count"],
        },
    }

    return {
        "inputs": {
            "current_age": current_age,
            "retire_age": retire_age,
            "years_to_retire": years_to_retire,
            "gender": gender,
            "pension_type": pension_type,
            "target_monthly_today_won": round(target_monthly_today_won),
            "salary_bracket_label": TAX_CREDIT_RATES[salary_bracket]["label"],
            "inflation_rate_pct": inflation_pct,
            "risk_profile": risk_profile,
            "stock_ratio": stock_ratio,
            "payout_years_fixed": payout_years_fixed,
            "selected_index": idx_bench["name"],
        },
        "national_pension": {
            "type": pension_type,
            "latest_month": nps_rec["latest_month"],
            "latest_recipients": nps_rec["latest_recipients"],
            "monthly_avg_won": nps_monthly_won,
            "avg_12m_won": nps_rec["avg_12m_monthly_won"],
            "coverage_pct": round(nps_coverage_pct, 1),
            "monthly_gap_today_won": round(monthly_gap_today_won),
            "life_expectancy_years": life_expectancy_years,
            "total_gap_today_won": round(total_gap_today_won),
            "monthly_gap_nominal_won": round(monthly_gap_nominal_won),
            "target_lump_sum_nominal_won": round(target_lump_sum_nominal_won),
        },
        "products": products_result,
        "asset_allocation": alloc_band,
        "market_insights": market_insights,
        "verification": {
            "nps_period": datasets["nps"]["period"],
            "life_ref_year": datasets["life"]["reference_year"],
            "pension_savings_rows": datasets["pension_savings"]["row_count"],
            "fund_products_count": datasets["fund_products"]["product_count"],
            "insurance_products_count": datasets["insurance"]["product_count"],
            "insurance_avg_rate_pct": datasets["insurance"]["avg_declared_rate"],
            "irp_products_count": datasets["irp"]["row_count"],
            "market_index_rows": datasets["market"]["stock_index_rows"],
            "krx300_period_change_pct": datasets["market"]["krx300_period_change"],
        },
    }


def generate_ai_report(sim_result: dict[str, Any]) -> tuple[str, str]:
    """Python이 계산한 수치와 실제 TOP 공시 상품·지수 데이터를 바탕으로 Gemini API 리포트를 생성합니다."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        logger.warning("GEMINI_API_KEY가 설정되지 않아 기본 요약 리포트를 반환합니다.")
        return _build_fallback_report(sim_result, reason="`.env` 파일에 `GEMINI_API_KEY`가 아직 입력되지 않았습니다."), "fallback"

    nps = sim_result["national_pension"]
    inp = sim_result["inputs"]
    alloc = sim_result["asset_allocation"]
    mi = sim_result["market_insights"]

    prods_summary = "\n".join(
        f"- {p['name']} ({p['payout_type']} {p['payout_years']}년, 순수익률 {p['net_return_pct']}%): "
        f"필요 월납입 {p['required_monthly_won']:,}원 | "
        f"월 30만원 납입 시 세후 월 {p['scenarios']['30']['net_monthly_real_won']:,}원, 연 세액공제 {p['scenarios']['30']['annual_tax_refund_won']:,}원"
        for p in sim_result["products"]
    )
    top_irp_txt = ", ".join(
        f"{x['product']}({x['provider']}, 3년연환산 {x['ret_3y_ann']}%, 보수 {x['fee']}%)"
        for x in mi["top_irp_products"][:3]
    )
    top_fund_txt = ", ".join(
        f"{x['company']}(5년 {x['ret_5y']}%, 수수료 {x['fee_5y']}%)"
        for x in mi["top_fund_companies"][:3]
    )

    prompt = f"""당신은 한국의 청년층을 위한 전문 연금·재무설계 어드바이저입니다.
아래 수치는 Python과 9개 공공·금융 공시 CSV에서 직접 계산·추출된 사실입니다.
수치나 상품명을 새로 지어내지 말고, 아래 데이터만 인용해 한국어 Markdown 전략 리포트를 작성하세요.

[사용자 조건]
- 나이: {inp['current_age']}세 → {inp['retire_age']}세 은퇴 ({inp['years_to_retire']}년 적립), 기대여명({inp['gender']}): {nps['life_expectancy_years']}년
- 국민연금({nps['type']}): 월 {nps['monthly_avg_won']:,}원 (생활비 {inp['target_monthly_today_won']:,}원 대비 충족률 {nps['coverage_pct']}%)
- 물가({inp['inflation_rate_pct']}%) 반영 은퇴 목표 목돈: {nps['target_lump_sum_nominal_won']:,}원
- 투자 성향: {inp['risk_profile']} (주식 {inp['stock_ratio']}% : 채권 {100 - inp['stock_ratio']}%)
- 선택 기준 지수: {alloc['selected_index']} (최근 1년 수익률 {alloc['index_1y_return_pct']}%, 변동성 {alloc['index_1y_vol_pct']}%, 최대낙폭 {alloc['index_mdd_1y_pct']}%)

[4대 개인연금 시뮬레이션 결과]
{prods_summary}

[공시 원자료 기반 추천 TOP 상품/운용사]
- IRP 디폴트옵션({mi['irp_risk_level']}) 상위: {top_irp_txt}
- 연금저축 자산운용/펀드 5년 상위: {top_fund_txt}

작성 구성 (각 항목은 핵심만 2~3줄로 간결하게, 전체 1,000자 내외 한국어 Markdown):
1. **핵심 진단 (국민연금 단독 시 현주소)**
2. **4대 연금 상품 전략 & 공시 TOP 상품 활용법**
3. **선택 지수({alloc['selected_index']}) 변동성 및 보험 중도해지 리스크**
4. **현실적인 월 납입 실행 플랜**"""

    candidate_models = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash",
        "gemini-3.8-flash",
    ]

    last_exc: Exception | None = None
    try:
        client = genai.Client(api_key=api_key, http_options={"timeout": 20000})
        for model_name in candidate_models:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config={"temperature": 0.4},
                )
                text = (response.text or "").strip()
                if text:
                    logger.info("Gemini API(%s) 맞춤형 리포트 생성 성공 (길이: %d자)", model_name, len(text))
                    return text, "gemini"
            except Exception as model_exc:
                last_exc = model_exc
                logger.warning("모델 %s 호출 실패(다음 모델로 자동 전환): %s", model_name, model_exc)
                continue
        raise last_exc or ValueError("모든 Gemini 모델 응답이 비어 있습니다.")
    except Exception as exc:
        logger.error("Gemini API 호출 실패: %s", exc)
        return _build_fallback_report(sim_result, reason=f"Gemini API 일시 혼잡/오류로 기본 요약을 표시합니다: {exc}"), "fallback"


def _build_fallback_report(sim_result: dict[str, Any], reason: str) -> str:
    nps = sim_result["national_pension"]
    inp = sim_result["inputs"]
    alloc = sim_result["asset_allocation"]
    mi = sim_result["market_insights"]
    best_30 = max(sim_result["products"], key=lambda p: p["scenarios"]["30"]["net_monthly_real_won"])
    top_irp = mi["top_irp_products"][0]["product"] if mi["top_irp_products"] else "-"
    top_fund = mi["top_fund_companies"][0]["company"] if mi["top_fund_companies"] else "-"

    return (
        f"> **안내:** {reason}\n> 아래 리포트는 9개 CSV 원자료 계산 수치를 바탕으로 생성된 기본 요약입니다.\n\n"
        f"### 1. 국민연금 단독 수령 진단\n"
        f"- **{nps['type']}** 기준 1인당 월평균 수령액은 **{nps['monthly_avg_won']:,}원**으로, "
        f"희망 월 생활비({inp['target_monthly_today_won']:,}원)의 **{nps['coverage_pct']}%** 수준입니다.\n"
        f"- 기대여명({nps['life_expectancy_years']}년) 기준 총 부족 자금은 **{nps['total_gap_today_won']:,}원**(현재가치)입니다.\n\n"
        f"### 2. 개인연금 상품 및 공시 TOP 활용 요약\n"
        f"- 월 30만 원 납입 시 세후 현재가치 월 수령액이 가장 높은 수단은 **{best_30['name']}**"
        f"(월 **{best_30['scenarios']['30']['net_monthly_real_won']:,}원**, 연 세액공제 **{best_30['scenarios']['30']['annual_tax_refund_won']:,}원**)입니다.\n"
        f"- **{mi['irp_risk_level']}** 디폴트옵션 상위 상품 예: **{top_irp}** / 연금저축펀드 5년 상위 운용사 예: **{top_fund}**\n"
        f"- 선택한 기준 지수(**{alloc['selected_index']}**)의 최근 1년 최대낙폭(MDD)은 **{alloc['index_mdd_1y_pct']}%**이므로, 장기 적립식 분산투자가 중요합니다."
    )


# ---------------------------------------------------------------------------
# 5. Flask 라우트
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def index():
    datasets = get_datasets()
    return render_template(
        "index.html",
        pension_types=datasets["nps"]["types"],
        risk_profiles=list(RISK_PROFILE_MAP.keys()),
        salary_brackets=TAX_CREDIT_RATES,
        market_indices=datasets["market"]["selectable_names"],
    )


@app.route("/analyze", methods=["POST"])
def analyze():
    try:
        data = request.get_json(silent=True) or {}
        logger.info("시뮬레이션 요청 수신: %s", data)

        required_fields = [
            "current_age",
            "retire_age",
            "gender",
            "pension_type",
            "target_monthly_expense",
            "salary_bracket",
            "risk_profile",
            "stock_ratio",
            "payout_years",
        ]
        for field in required_fields:
            if field not in data or str(data[field]).strip() == "":
                return jsonify({"error": f"필수 입력 항목({field})이 누락되었습니다."}), 400

        current_age = int(data["current_age"])
        retire_age = int(data["retire_age"])
        target_expense = float(data["target_monthly_expense"])
        inflation_rate = float(data.get("inflation_rate", DEFAULT_INFLATION_RATE_PCT))
        stock_ratio = int(data["stock_ratio"])
        payout_years = int(data["payout_years"])

        if not (19 <= current_age <= 64):
            return jsonify({"error": "현재 나이는 19세 이상 64세 이하로 입력해 주세요."}), 400
        if not (55 <= retire_age <= 75) or retire_age <= current_age:
            return jsonify({"error": "은퇴 예정 나이는 현재 나이보다 많고 55~75세 사이여야 합니다."}), 400
        if not (50 <= target_expense <= 2000):
            return jsonify({"error": "희망 노후 월 생활비는 50만 원 ~ 2,000만 원 사이로 입력해 주세요."}), 400
        if not (0.0 <= inflation_rate <= 10.0):
            return jsonify({"error": "물가상승률은 0% ~ 10% 사이로 입력해 주세요."}), 400
        if not (0 <= stock_ratio <= 100):
            return jsonify({"error": "주식 비중은 0% ~ 100% 사이여야 합니다."}), 400
        if not (5 <= payout_years <= 40):
            return jsonify({"error": "확정기간형 인출 기간은 5년 ~ 40년 사이여야 합니다."}), 400

        datasets = get_datasets()
        if data["pension_type"] not in datasets["nps"]["records"]:
            return jsonify({"error": "유효하지 않은 국민연금 가입 유형입니다."}), 400
        if data["salary_bracket"] not in TAX_CREDIT_RATES:
            return jsonify({"error": "유효하지 않은 총급여 구간입니다."}), 400
        if data["risk_profile"] not in RISK_PROFILE_MAP:
            return jsonify({"error": "유효하지 않은 투자 성향입니다."}), 400
        if data["gender"] not in ("전체", "남자", "여자"):
            return jsonify({"error": "유효하지 않은 성별 기준입니다."}), 400

        sim_result = run_simulation(data)

        logger.info(
            "계산 완료(즉시 반환): 국민연금=%d원, 목표목돈=%d원, 지수=%s",
            sim_result["national_pension"]["monthly_avg_won"],
            sim_result["national_pension"]["target_lump_sum_nominal_won"],
            sim_result["inputs"]["selected_index"],
        )

        return jsonify({"simulation": sim_result})

    except ValueError as ve:
        logger.warning("입력값 형식 오류: %s", ve)
        return jsonify({"error": "숫자 입력 형식이 올바르지 않습니다. 입력값을 확인해 주세요."}), 400
    except Exception as exc:
        logger.exception("분석 처리 중 서버 오류 발생: %s", exc)
        return jsonify({"error": f"분석 중 오류가 발생했습니다: {exc}"}), 500


@app.route("/api/products/search", methods=["GET"])
def search_products():
    """IRP·연금저축펀드·연금저축보험 전체 공시 상품 실시간 검색 API."""
    tab = request.args.get("tab", "fund").strip()
    query = request.args.get("q", "").strip().lower()
    risk_level = request.args.get("risk_level", "중위험").strip()
    try:
        limit = min(50, max(5, int(request.args.get("limit", 20))))
    except ValueError:
        limit = 20

    datasets = get_datasets()
    if tab == "irp":
        all_items = datasets["irp"]["all_products_list"]
        default_items = datasets["irp"]["top_by_risk"].get(risk_level, all_items[:10])
        search_fields = ("product", "provider", "product_type", "risk_level")
    elif tab == "ins":
        all_items = datasets["insurance"]["all_products_list"]
        default_items = datasets["insurance"]["top_products"]
        search_fields = ("product", "company")
    else:
        all_items = datasets["fund_products"]["all_products_list"]
        default_items = datasets["fund_products"]["top_products"]
        search_fields = ("product", "company", "fund_type")

    if not query:
        return jsonify({
            "items": default_items,
            "total_matches": len(all_items),
            "total_count": len(all_items),
            "is_filtered": False,
        })

    tokens = [t for t in query.split() if t]
    matches = [
        item for item in all_items
        if all(
            any(tok in str(item.get(f, "")).lower() for f in search_fields)
            for tok in tokens
        )
    ]
    return jsonify({
        "items": matches[:limit],
        "total_matches": len(matches),
        "total_count": len(all_items),
        "is_filtered": True,
    })


@app.route("/ai-report", methods=["POST"])
def ai_report():
    """계산 완료된 시뮬레이션 JSON을 받아 Gemini AI 맞춤형 리포트만 비동기로 생성합니다."""
    try:
        data = request.get_json(silent=True) or {}
        sim_result = data.get("simulation")
        if not sim_result or "national_pension" not in sim_result:
            return jsonify({"error": "시뮬레이션 결과 데이터가 누락되었습니다."}), 400

        report_text, ai_source = generate_ai_report(sim_result)
        return jsonify({"ai_report": report_text, "ai_source": ai_source})
    except Exception as exc:
        logger.exception("AI 리포트 생성 중 오류: %s", exc)
        return jsonify({"error": f"AI 리포트 생성 중 오류가 발생했습니다: {exc}"}), 500


if __name__ == "__main__":
    get_datasets()
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="127.0.0.1", port=5000, debug=debug_mode)
