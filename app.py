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

# 상품별 세제·수령 방식 규칙
PRODUCT_RULES = {
    "연금저축펀드": {
        "tax_deductible": True,
        "annual_deduct_limit_won": 6_000_000,
        "pension_income_tax_rate": 0.055,  # 55~69세 기준 5.5% (지방소득세 포함)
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
        "pension_income_tax_rate": 0.0,  # 비과세 요건(10년 이상 유지 등) 충족 시 0%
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

    # 병합 헤더로 인해 발생하는 Unnamed 상위 컬럼명을 직전 월 이름으로 채움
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
    for c0, c1 in df.columns[1:]:
        if c0 not in month_names:
            month_names.append(c0)

    latest_month = month_names[-1]
    records = {}
    for _, row in df.iterrows():
        p_type = str(row[type_col]).strip()
        if not p_type or p_type == "nan":
            continue

        # 12개월 전체 합산 평균 및 최근월 수치 계산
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
    """금융감독원 연금저축_비교공시.csv에서 펀드/보험 평균 수익률과 수수료율을 계산합니다."""
    path = DATA_DIR / "연금저축_비교공시.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", skiprows=6, header=[0, 1])

    companies = df.iloc[:, 0].astype(str)
    ret_5y = pd.to_numeric(df.iloc[:, 7], errors="coerce")
    ret_10y = pd.to_numeric(df.iloc[:, 9], errors="coerce")
    fee_5y = pd.to_numeric(df.iloc[:, 11], errors="coerce")
    fee_10y = pd.to_numeric(df.iloc[:, 13], errors="coerce")

    is_ins = companies.str.contains("보험|생명|화재", na=False)
    is_fund = companies.str.contains("자산운용|투자|증권", na=False)

    fund_ret_5y = float(ret_5y[is_fund].mean())
    fund_fee_5y = float(fee_5y[is_fund].mean())
    ins_ret_5y = float(ret_5y[is_ins].mean())
    ins_fee_5y = float(fee_5y[is_ins].mean())

    return {
        "row_count": len(df),
        "fund_avg_return_5y": round(fund_ret_5y, 2),
        "fund_avg_fee_5y": round(fund_fee_5y, 2),
        "fund_avg_return_10y": round(float(ret_10y[is_fund].mean()), 2),
        "fund_avg_fee_10y": round(float(fee_10y[is_fund].mean()), 2),
        "ins_avg_return_5y": round(ins_ret_5y, 2),
        "ins_avg_fee_5y": round(ins_fee_5y, 2),
    }


def load_insurance_product_data() -> dict[str, Any]:
    """연금저축보험_상품비교_20261201152717593.csv(헤더 없음)에서 공시이율·환급률을 계산합니다."""
    path = DATA_DIR / "연금저축보험_상품비교_20261201152717593.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", header=None)

    rates = df.iloc[:, 11].apply(_clean_number).dropna()
    refund_10y = df[df.iloc[:, 2] == 10].iloc[:, 5].apply(_clean_number).dropna()
    refund_15y = df[df.iloc[:, 2] == 15].iloc[:, 5].apply(_clean_number).dropna()

    return {
        "row_count": len(df),
        "product_count": int(df.iloc[:, 1].nunique()),
        "avg_declared_rate": round(float(rates.mean()), 2),
        "min_declared_rate": round(float(rates.min()), 2),
        "max_declared_rate": round(float(rates.max()), 2),
        "avg_refund_rate_10y": round(float(refund_10y.mean()), 2) if len(refund_10y) else 105.0,
        "avg_refund_rate_15y": round(float(refund_15y.mean()), 2) if len(refund_15y) else 113.0,
        # 공시이율 대비 장기 사업비 반영(약 0.55%p 차감 추정)
        "estimated_expense_drag": 0.55,
    }


def load_irp_default_option_data() -> dict[str, Any]:
    """퇴직연금_디폴트옵션_비교공시.csv에서 위험등급별 수익률과 합성총보수를 계산합니다."""
    path = DATA_DIR / "퇴직연금_디폴트옵션_비교공시.csv"
    df = pd.read_csv(path, encoding="utf-8-sig", skiprows=6, header=[0, 1])

    risk_col = df.iloc[:, 4].astype(str).str.strip()
    by_risk: dict[str, dict[str, float]] = {}

    for level in ["초저위험", "저위험", "중위험", "고위험"]:
        sub = df[risk_col == level]
        y1 = pd.to_numeric(sub.iloc[:, 11], errors="coerce").dropna()
        y3_cum = pd.to_numeric(sub.iloc[:, 12], errors="coerce").dropna()
        fee = pd.to_numeric(sub.iloc[:, 13], errors="coerce").dropna()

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

    return {"row_count": len(df), "by_risk": by_risk}


def load_market_index_data() -> dict[str, Any]:
    """KRX/KOSPI 4개 지수 CSV에서 최근 1년 시세·등락률·연환산 변동성을 계산합니다."""
    idx_df = pd.read_csv(DATA_DIR / "stock_market_index_20251201_20261130.csv", encoding="utf-8-sig")
    kospi_df = pd.read_csv(DATA_DIR / "KOSPI_전체지수_시세.csv", encoding="cp949")
    krx_chg_df = pd.read_csv(DATA_DIR / "KRX_전체지수_등락률.csv", encoding="cp949")
    krx_quote_df = pd.read_csv(DATA_DIR / "KRX_전체지수_시세.csv", encoding="cp949")

    benchmarks = {}
    for name, cat in [("코스피", "KOSPI시리즈"), ("코스피 200", "KOSPI시리즈"), ("KRX 300", "KRX시리즈")]:
        sub = idx_df[(idx_df["지수명"] == name) & (idx_df["지수분류명"] == cat)].sort_values("기준일자")
        daily_ret = pd.to_numeric(sub["등락률"], errors="coerce").dropna()
        if len(daily_ret) > 10:
            ann_ret = ((1.0 + daily_ret / 100.0).prod() ** (252.0 / len(daily_ret)) - 1.0) * 100.0
            ann_vol = float(daily_ret.std() * np.sqrt(252.0))
        else:
            ann_ret, ann_vol = 7.0, 18.0

        last_close = _clean_number(sub.iloc[-1]["종가"]) if len(sub) else 0.0
        benchmarks[name] = {
            "trading_days": int(len(daily_ret)),
            "last_close": round(last_close, 2),
            "ann_return_1y": round(float(ann_ret), 2),
            "ann_vol_1y": round(ann_vol, 2),
        }

    # KRX_전체지수_등락률에서 대표 지수 1건 참고 추출
    krx300_row = krx_chg_df[krx_chg_df["지수명"] == "KRX 300"]
    krx300_period_chg = (
        round(_clean_number(krx300_row.iloc[0]["등락률"]), 2) if len(krx300_row) else 0.0
    )

    return {
        "stock_index_rows": len(idx_df),
        "kospi_quote_count": len(kospi_df),
        "krx_quote_count": len(krx_quote_df),
        "krx300_period_change": krx300_period_chg,
        "benchmarks": benchmarks,
    }


def get_datasets() -> dict[str, Any]:
    """9개 CSV 데이터를 한 번만 로드해 메모리에 캐시합니다."""
    if not _DATA_CACHE:
        logger.info("9개 원자료 CSV 파일 로딩 시작...")
        _DATA_CACHE["nps"] = load_nps_data()
        _DATA_CACHE["life"] = load_life_expectancy_data()
        _DATA_CACHE["pension_savings"] = load_pension_savings_data()
        _DATA_CACHE["insurance"] = load_insurance_product_data()
        _DATA_CACHE["irp"] = load_irp_default_option_data()
        _DATA_CACHE["market"] = load_market_index_data()
        logger.info("9개 원자료 CSV 파일 로딩 완료.")
    return _DATA_CACHE


# ---------------------------------------------------------------------------
# 4. 복리 적립·역산·인출(확정기간형 vs 종신형) 재무 계산 헬퍼
# ---------------------------------------------------------------------------
def fv_monthly(monthly_payment: float, annual_rate: float, years: int) -> float:
    """매월 동일 금액 납입 시 은퇴 시점 미래가치(원)를 계산합니다."""
    months = years * 12
    if months <= 0:
        return 0.0
    r_m = annual_rate / 12.0
    if abs(r_m) < 1e-9:
        return monthly_payment * months
    return monthly_payment * (((1.0 + r_m) ** months - 1.0) / r_m) * (1.0 + r_m)


def required_monthly_payment(target_fv: float, annual_rate: float, years: int) -> float:
    """목표 목돈(target_fv)을 모으기 위해 매월 필요한 납입액(원)을 역산합니다."""
    if target_fv <= 0 or years <= 0:
        return 0.0
    months = years * 12
    r_m = annual_rate / 12.0
    if abs(r_m) < 1e-9:
        return target_fv / months
    factor = (((1.0 + r_m) ** months - 1.0) / r_m) * (1.0 + r_m)
    return target_fv / factor


def monthly_annuity_payout(lump_sum: float, post_retire_rate: float, payout_years: float) -> float:
    """은퇴 적립금을 지정 기간(확정기간 또는 기대여명 종신) 동안 매월 인출할 때의 월 수령액(원)입니다."""
    months = max(1, int(round(payout_years * 12)))
    if lump_sum <= 0:
        return 0.0
    r_m = post_retire_rate / 12.0
    if abs(r_m) < 1e-9:
        return lump_sum / months
    return lump_sum * (r_m / (1.0 - (1.0 + r_m) ** (-months)))


def get_expected_net_rates(datasets: dict[str, Any], risk_profile: str, stock_ratio: int) -> dict[str, Any]:
    """원자료 CSV 공시 데이터와 투자 성향을 매칭해 상품 4종의 세전/수수료 차감 후 순수익률을 산출합니다."""
    ps = datasets["pension_savings"]
    ins = datasets["insurance"]
    irp = datasets["irp"]["by_risk"]

    # 성향별 기대수익률 기준 (초보자가 납득할 수 있도록 장기 평균 + 공시 데이터 결합)
    # 단기 1년 급등락 왜곡을 막기 위해 장기 주식 기대수익률은 7.5% 기준에 KRX 실측 참고, 채권은 3.2% 기준
    long_term_stock_ret = 0.075
    long_term_bond_ret = 0.032
    alloc_gross_ret = (stock_ratio / 100.0) * long_term_stock_ret + ((100 - stock_ratio) / 100.0) * long_term_bond_ret

    # 1) 연금저축펀드: 자산배분/성향 기반 기대수익률 - 금감원 공시 펀드 평균 수수료(1.06%)
    fund_fee = ps["fund_avg_fee_5y"] / 100.0
    if risk_profile == "안정형":
        fund_gross = max(0.038, alloc_gross_ret)
    elif risk_profile == "중립형":
        fund_gross = max(0.055, alloc_gross_ret)
    else:
        fund_gross = max(0.072, alloc_gross_ret)
    fund_net = max(0.015, fund_gross - fund_fee)

    # 2) IRP: 퇴직연금 디폴트옵션 공시 위험등급별 수익률·합성총보수 반영
    irp_level = RISK_PROFILE_MAP[risk_profile]["irp_risk_level"]
    irp_info = irp[irp_level]
    # 3년 연환산이 최근 강세장으로 높을 경우 장기 시뮬레이션 상한(8.5%)으로 안정화
    irp_gross_raw = irp_info["return_3y_ann"] / 100.0
    irp_gross = min(0.085, max(0.025, irp_gross_raw))
    irp_fee = irp_info["fee"] / 100.0
    irp_net = max(0.015, irp_gross - irp_fee)

    # 3) 연금저축보험: 상품비교 공시이율 평균(2.31%) - 사업비/수수료 드래그
    ins_declared = ins["avg_declared_rate"] / 100.0
    ins_fee = ps["ins_avg_fee_5y"] / 100.0
    sav_ins_net = max(0.012, ins_declared - (ins_fee * 0.5))

    # 4) 일반 연금보험 (저축성): 공시이율 평균 기반, 사업비(약 0.55%) 차감
    gen_ins_net = max(0.012, ins_declared - (ins["estimated_expense_drag"] / 100.0))

    return {
        "연금저축펀드": {
            "gross_pct": round(fund_gross * 100, 2),
            "fee_pct": round(fund_fee * 100, 2),
            "net_pct": round(fund_net * 100, 2),
            "source_note": f"자산배분(주식 {stock_ratio}%:채권 {100-stock_ratio}%) 및 금감원 공시 펀드 평균 수수료({ps['fund_avg_fee_5y']}%) 반영",
        },
        "IRP (개인형 퇴직연금)": {
            "gross_pct": round(irp_gross * 100, 2),
            "fee_pct": round(irp_fee * 100, 2),
            "net_pct": round(irp_net * 100, 2),
            "source_note": f"디폴트옵션 '{irp_level}' 공시 3년 연환산({irp_info['return_3y_ann']}%, 장기상한 8.5% 적용) - 합성총보수({irp_info['fee']}%)",
        },
        "연금저축보험": {
            "gross_pct": round(ins_declared * 100, 2),
            "fee_pct": round((ins_fee * 0.5) * 100, 2),
            "net_pct": round(sav_ins_net * 100, 2),
            "source_note": f"금감원 상품비교 공시이율 평균({ins['avg_declared_rate']}%) 및 보험권 수수료 반영",
        },
        "연금보험 (일반 저축성)": {
            "gross_pct": round(ins_declared * 100, 2),
            "fee_pct": round(ins["estimated_expense_drag"], 2),
            "net_pct": round(gen_ins_net * 100, 2),
            "source_note": f"공시이율 평균({ins['avg_declared_rate']}%) - 사업비율({ins['estimated_expense_drag']}%) 반영 (비과세)",
        },
    }


def run_simulation(payload: dict[str, Any]) -> dict[str, Any]:
    """사용자 입력과 9개 CSV 원자료를 결합해 전체 시뮬레이션 결과를 산출합니다."""
    datasets = get_datasets()

    current_age = int(payload["current_age"])
    retire_age = int(payload["retire_age"])
    gender = payload["gender"]
    pension_type = payload["pension_type"]
    target_monthly_man = float(payload["target_monthly_expense"])
    salary_bracket = payload["salary_bracket"]
    inflation_pct = float(payload["inflation_rate"])
    risk_profile = payload["risk_profile"]
    stock_ratio = int(payload["stock_ratio"])
    payout_years_fixed = int(payload["payout_years"])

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

    # 3) 물가상승률 반영 은퇴 시점 필요 월 부족분 및 목표 목돈(명목 가치)
    inflation_factor = (1.0 + inflation_rate) ** years_to_retire
    monthly_gap_nominal_won = monthly_gap_today_won * inflation_factor
    # 은퇴 후 인출기 보수적 실질수익률(연 2.5% 가정) 기준 필요 목돈 계산
    post_retire_rate = 0.025
    r_m_post = post_retire_rate / 12.0
    total_payout_months = max(1, int(round(life_expectancy_years * 12)))
    if monthly_gap_nominal_won > 0:
        target_lump_sum_nominal_won = monthly_gap_nominal_won * (1.0 - (1.0 + r_m_post) ** (-total_payout_months)) / r_m_post
    else:
        target_lump_sum_nominal_won = 0.0

    # 4) 세액공제율 및 상품별 순수익률
    tax_credit_rate = TAX_CREDIT_RATES[salary_bracket]["rate"]
    net_rates = get_expected_net_rates(datasets, risk_profile, stock_ratio)

    scenario_amounts_man = [10, 30, 50]
    products_result = []

    for prod_name, rule in PRODUCT_RULES.items():
        rate_info = net_rates[prod_name]
        net_r = rate_info["net_pct"] / 100.0
        payout_period = payout_years_fixed if rule["payout_type"] == "확정기간형" else life_expectancy_years

        # (A) 목표 목돈(세후 수령 기준) 달성을 위한 역산 월 필요 납입액
        # 수령 시 연금소득세만큼 목표 목돈을 gross-up
        tax_factor = 1.0 - rule["pension_income_tax_rate"]
        gross_target_lump = target_lump_sum_nominal_won / tax_factor if tax_factor > 0 else target_lump_sum_nominal_won
        req_monthly_won = required_monthly_payment(gross_target_lump, net_r, years_to_retire)

        # (B) 월 10/30/50만 원 납입 시나리오
        scenarios = {}
        for amt_man in scenario_amounts_man:
            amt_won = amt_man * 10_000
            accum_nominal = fv_monthly(amt_won, net_r, years_to_retire)
            # 현재 가치 환산 적립금 (물가 할인)
            accum_real = accum_nominal / inflation_factor

            # 연간 세액공제 환급액
            if rule["tax_deductible"]:
                eligible_annual = min(amt_won * 12, rule["annual_deduct_limit_won"])
                annual_tax_refund = eligible_annual * tax_credit_rate
            else:
                annual_tax_refund = 0.0

            # 은퇴 후 월 수령액 (세전 / 세후, 현재 가치 및 명목 가치)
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

    # 5) 자산배분 변동성 밴드 (주식:채권 비율에 따른 월 30만 원 납입 시 보수/기본/낙관 범위)
    kospi_bench = datasets["market"]["benchmarks"].get("코스피", {"ann_return_1y": 34.2, "ann_vol_1y": 58.2})
    # 장기(20~35년) 연환산 변동성은 단기 1년 급변동(58%) 대비 장기 평균 회귀를 반영해 주식 16%, 채권 4% 기준 스케일링
    stock_vol_lt = 0.16
    bond_vol_lt = 0.04
    port_vol = math.sqrt(((stock_ratio / 100.0) * stock_vol_lt) ** 2 + (((100 - stock_ratio) / 100.0) * bond_vol_lt) ** 2)
    base_rate = (stock_ratio / 100.0) * 0.075 + ((100 - stock_ratio) / 100.0) * 0.032 - 0.008
    # 장기 분산 효과(1/sqrt(T))를 반영한 연평균 수익률 신뢰구간
    horizon_se = port_vol / math.sqrt(max(1, years_to_retire))
    rate_conservative = max(0.01, base_rate - horizon_se)
    rate_optimistic = min(0.12, base_rate + horizon_se)

    sample_contrib = 300_000
    alloc_band = {
        "stock_ratio": stock_ratio,
        "bond_ratio": 100 - stock_ratio,
        "expected_net_pct": round(base_rate * 100, 2),
        "portfolio_vol_pct": round(port_vol * 100, 2),
        "conservative_rate_pct": round(rate_conservative * 100, 2),
        "optimistic_rate_pct": round(rate_optimistic * 100, 2),
        "accum_30m_conservative_real": round(fv_monthly(sample_contrib, rate_conservative, years_to_retire) / inflation_factor),
        "accum_30m_base_real": round(fv_monthly(sample_contrib, base_rate, years_to_retire) / inflation_factor),
        "accum_30m_optimistic_real": round(fv_monthly(sample_contrib, rate_optimistic, years_to_retire) / inflation_factor),
        "krx_kospi_1y_return_pct": kospi_bench["ann_return_1y"],
        "krx_kospi_1y_vol_pct": kospi_bench["ann_vol_1y"],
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
        "verification": {
            "nps_period": datasets["nps"]["period"],
            "life_ref_year": datasets["life"]["reference_year"],
            "pension_savings_rows": datasets["pension_savings"]["row_count"],
            "insurance_products_count": datasets["insurance"]["product_count"],
            "insurance_avg_rate_pct": datasets["insurance"]["avg_declared_rate"],
            "irp_products_count": datasets["irp"]["row_count"],
            "market_index_rows": datasets["market"]["stock_index_rows"],
            "krx300_period_change_pct": datasets["market"]["krx300_period_change"],
        },
    }


def generate_ai_report(sim_result: dict[str, Any]) -> tuple[str, str]:
    """Python이 계산한 수치를 바탕으로 Gemini API에 맞춤형 해설 리포트를 요청합니다."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        logger.warning("GEMINI_API_KEY가 설정되지 않아 기본 요약 리포트를 반환합니다.")
        return _build_fallback_report(sim_result, reason="`.env` 파일에 `GEMINI_API_KEY`가 아직 입력되지 않았습니다."), "fallback"

    nps = sim_result["national_pension"]
    inp = sim_result["inputs"]
    prods_summary = "\n".join(
        f"- {p['name']} ({p['payout_type']} {p['payout_years']}년, 순수익률 {p['net_return_pct']}%): "
        f"목표 달성 필요 월납입 {p['required_monthly_won']:,}원 | "
        f"월 30만원 납입 시 은퇴 후 세후 월 {p['scenarios']['30']['net_monthly_real_won']:,}원(현재가치), "
        f"연 세액공제 환급 {p['scenarios']['30']['annual_tax_refund_won']:,}원"
        for p in sim_result["products"]
    )

    prompt = f"""당신은 한국의 청년층을 위한 친절하고 전문적인 연금·재무설계 전문가입니다.
아래에 제공된 모든 수치는 Python과 공공·금융 공시 원자료(CSV)로 정확히 계산된 값입니다.
숫자를 새로 창작하거나 변경하지 말고, 반드시 제공된 수치만 인용해 맞춤형 해석 리포트를 한국어 Markdown으로 작성하세요.

[사용자 조건]
- 나이: 현재 {inp['current_age']}세 → {inp['retire_age']}세 은퇴 예정 (적립 기간 {inp['years_to_retire']}년)
- 성별 기준 기대여명: {inp['gender']} 기준 은퇴 후 {nps['life_expectancy_years']}년
- 예상 국민연금 유형: {nps['type']}
- 희망 노후 월 생활비(현재가치): {inp['target_monthly_today_won']:,}원
- 총급여 구간: {inp['salary_bracket_label']}
- 투자 성향: {inp['risk_profile']} (주식 {inp['stock_ratio']}% : 채권 {100 - inp['stock_ratio']}%)
- 물가상승률 가정: 연 {inp['inflation_rate_pct']}%

[국민연금 원자료 계산 결과]
- 1인당 월평균 수령액: {nps['monthly_avg_won']:,}원 (생활비 충족률 {nps['coverage_pct']}%)
- 월 부족분(현재가치): {nps['monthly_gap_today_won']:,}원
- 기대여명 기준 총 부족 자금(현재가치): {nps['total_gap_today_won']:,}원
- 물가 반영 은퇴 시점 필요 목표 목돈: {nps['target_lump_sum_nominal_won']:,}원

[4대 개인연금 상품 비교 결과]
{prods_summary}

작성 구성 (각 섹션은 간결하고 실용적으로):
1. **핵심 진단 (국민연금 단독 시 현주소)**
2. **4대 개인연금 상품별 전략 비교 (세액공제·비과세·확정형 vs 종신형)**
3. **현실적인 실행 플랜 (월 10/30/50만 원 납입 및 조합 추천)**
4. **주의할 점 (물가상승률·수수료·중도해지 리스크)**"""

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        text = (response.text or "").strip()
        if not text:
            raise ValueError("Gemini API 응답이 비어 있습니다.")
        logger.info("Gemini API 맞춤형 리포트 생성 성공 (길이: %d자)", len(text))
        return text, "gemini"
    except Exception as exc:
        logger.error("Gemini API 호출 실패: %s", exc)
        return _build_fallback_report(sim_result, reason=f"Gemini API 호출 중 오류가 발생했습니다: {exc}"), "fallback"


def _build_fallback_report(sim_result: dict[str, Any], reason: str) -> str:
    """API 키 미설정/오류 시에도 계산 수치 기반 기본 리포트를 제공합니다."""
    nps = sim_result["national_pension"]
    inp = sim_result["inputs"]
    best_30 = max(sim_result["products"], key=lambda p: p["scenarios"]["30"]["net_monthly_real_won"])
    return (
        f"> **안내:** {reason}\n> 아래 리포트는 원자료 계산 수치를 바탕으로 생성된 기본 요약입니다.\n\n"
        f"### 1. 국민연금 단독 수령 진단\n"
        f"- **{nps['type']}** 기준 1인당 월평균 수령액은 **{nps['monthly_avg_won']:,}원**으로, "
        f"희망 월 생활비({inp['target_monthly_today_won']:,}원)의 **{nps['coverage_pct']}%** 수준입니다.\n"
        f"- 매달 **{nps['monthly_gap_today_won']:,}원**이 부족하며, 은퇴 후 기대여명({nps['life_expectancy_years']}년) 기준 "
        f"총 부족 자금은 **{nps['total_gap_today_won']:,}원**(현재가치)입니다.\n\n"
        f"### 2. 개인연금 상품별 비교 요약\n"
        f"- **{inp['risk_profile']}** 성향과 자산배분(주식 {inp['stock_ratio']}% : 채권 {100-inp['stock_ratio']}%) 기준, "
        f"월 30만 원 납입 시 세후 현재가치 월 수령액이 가장 높은 수단은 **{best_30['name']}**"
        f"(월 **{best_30['scenarios']['30']['net_monthly_real_won']:,}원**, 연 세액공제 **{best_30['scenarios']['30']['annual_tax_refund_won']:,}원**)입니다.\n"
        f"- 세액공제(연금저축·IRP)로 연말정산 환급을 극대화하면서, 종신 수령이나 비과세가 필요하다면 연금보험을 혼합하는 전략을 고려해 보세요."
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
        verification={
            "nps_period": datasets["nps"]["period"],
            "life_ref_year": datasets["life"]["reference_year"],
            "irp_count": datasets["irp"]["row_count"],
            "ins_count": datasets["insurance"]["product_count"],
        },
    )


@app.route("/analyze", methods=["POST"])
def analyze():
    try:
        data = request.get_json(silent=True) or {}
        logger.info("시뮬레이션 요청 수신: %s", data)

        # 입력 검증
        required_fields = [
            "current_age",
            "retire_age",
            "gender",
            "pension_type",
            "target_monthly_expense",
            "salary_bracket",
            "inflation_rate",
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
        inflation_rate = float(data["inflation_rate"])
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
        ai_report, ai_source = generate_ai_report(sim_result)

        logger.info(
            "계산 완료: 국민연금=%d원, 목표목돈=%d원, AI=%s",
            sim_result["national_pension"]["monthly_avg_won"],
            sim_result["national_pension"]["target_lump_sum_nominal_won"],
            ai_source,
        )

        return jsonify({
            "simulation": sim_result,
            "ai_report": ai_report,
            "ai_source": ai_source,
        })

    except ValueError as ve:
        logger.warning("입력값 형식 오류: %s", ve)
        return jsonify({"error": "숫자 입력 형식이 올바르지 않습니다. 입력값을 확인해 주세요."}), 400
    except Exception as exc:
        logger.exception("분석 처리 중 서버 오류 발생: %s", exc)
        return jsonify({"error": f"분석 중 오류가 발생했습니다: {exc}"}), 500


if __name__ == "__main__":
    get_datasets()
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="127.0.0.1", port=5000, debug=debug_mode)
