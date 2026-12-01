const form = document.getElementById("sim-form");
const errorBox = document.getElementById("error-box");
const loadingBox = document.getElementById("loading-box");
const emptyState = document.getElementById("empty-state");
const resultsSection = document.getElementById("results-section");
const stockSlider = document.getElementById("stock_ratio");
const stockVal = document.getElementById("stock_ratio_val");
const bondVal = document.getElementById("bond_ratio_val");
const riskSelect = document.getElementById("risk_profile");
const copyBtn = document.getElementById("copy-btn");
const downloadBtn = document.getElementById("download-btn");

let cashflowChartInstance = null;
let requiredChartInstance = null;
let latestResponseData = null;

function formatWon(won) {
  const num = Math.round(Number(won) || 0);
  if (Math.abs(num) >= 100_000_000) {
    const eok = Math.floor(num / 100_000_000);
    const man = Math.round((num % 100_000_000) / 10_000);
    return man > 0 ? `${eok}억 ${man.toLocaleString()}만 원` : `${eok}억 원`;
  }
  if (Math.abs(num) >= 10_000) {
    return `${Math.round(num / 10_000).toLocaleString()}만 원`;
  }
  return `${num.toLocaleString()}원`;
}

function showError(msg) {
  errorBox.textContent = msg;
  errorBox.classList.remove("hidden");
}

function clearError() {
  errorBox.textContent = "";
  errorBox.classList.add("hidden");
}

stockSlider.addEventListener("input", () => {
  const s = Number(stockSlider.value);
  stockVal.textContent = s;
  bondVal.textContent = 100 - s;
});

riskSelect.addEventListener("change", () => {
  const map = { 안정형: 20, 중립형: 50, 공격형: 80 };
  const target = map[riskSelect.value] ?? 50;
  stockSlider.value = target;
  stockVal.textContent = target;
  bondVal.textContent = 100 - target;
});

function validateInputs(payload) {
  if (payload.current_age < 19 || payload.current_age > 64) {
    return "현재 나이는 19세 이상 64세 이하로 입력해 주세요.";
  }
  if (payload.retire_age < 55 || payload.retire_age > 75 || payload.retire_age <= payload.current_age) {
    return "은퇴 희망 나이는 현재 나이보다 많고 55~75세 사이여야 합니다.";
  }
  if (payload.target_monthly_expense < 50 || payload.target_monthly_expense > 2000) {
    return "희망 노후 월 생활비는 50만 원 ~ 2,000만 원 사이로 입력해 주세요.";
  }
  if (payload.inflation_rate < 0 || payload.inflation_rate > 10) {
    return "물가상승률은 0% ~ 10% 사이여야 합니다.";
  }
  return null;
}

function renderCharts(sim) {
  const npsMonthly = sim.national_pension.monthly_avg_won;
  const bestProd = sim.products.reduce((best, cur) =>
    cur.scenarios["30"].net_monthly_real_won > best.scenarios["30"].net_monthly_real_won ? cur : best
  );

  const labels = ["국민연금 단독", "+ 월 10만 납입", "+ 월 30만 납입", "+ 월 50만 납입"];
  const npsSeries = [npsMonthly, npsMonthly, npsMonthly, npsMonthly].map((v) => Math.round(v / 10_000));
  const privSeries = [
    0,
    Math.round(bestProd.scenarios["10"].net_monthly_real_won / 10_000),
    Math.round(bestProd.scenarios["30"].net_monthly_real_won / 10_000),
    Math.round(bestProd.scenarios["50"].net_monthly_real_won / 10_000),
  ];

  if (cashflowChartInstance) cashflowChartInstance.destroy();
  cashflowChartInstance = new Chart(document.getElementById("cashflowChart"), {
    type: "bar",
    data: {
      labels,
      datasets: [
        { label: "국민연금 (만 원)", data: npsSeries, backgroundColor: "#1a56db" },
        { label: `${bestProd.name} 세후 (만 원)`, data: privSeries, backgroundColor: "#0e9f6e" },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { stacked: true },
        y: { stacked: true, title: { display: true, text: "월 수령액 (만 원, 현재가치)" } },
      },
    },
  });

  if (requiredChartInstance) requiredChartInstance.destroy();
  requiredChartInstance = new Chart(document.getElementById("requiredChart"), {
    type: "bar",
    data: {
      labels: sim.products.map((p) => p.name),
      datasets: [
        {
          label: "목표 달성 필요 월 납입액 (만 원)",
          data: sim.products.map((p) => Math.round(p.required_monthly_won / 10_000)),
          backgroundColor: ["#1a56db", "#2563eb", "#0e9f6e", "#f59e0b"],
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        y: { title: { display: true, text: "월 납입액 (만 원)" } },
      },
    },
  });
}

function renderResults(data) {
  latestResponseData = data;
  const sim = data.simulation;
  const nps = sim.national_pension;
  const inp = sim.inputs;

  document.getElementById("kpi-nps-monthly").textContent = `${nps.monthly_avg_won.toLocaleString()}원`;
  document.getElementById("kpi-nps-sub").textContent = `${nps.type} (${nps.latest_month} 기준)`;

  document.getElementById("kpi-coverage").textContent = `${nps.coverage_pct}%`;
  document.getElementById("kpi-gap-monthly").textContent = `월 부족분: ${formatWon(nps.monthly_gap_today_won)}`;

  document.getElementById("kpi-total-gap").textContent = formatWon(nps.total_gap_today_won);
  document.getElementById("kpi-life-exp").textContent = `${inp.retire_age}세 은퇴 후 기대여명 ${nps.life_expectancy_years}년`;

  document.getElementById("kpi-target-lump").textContent = formatWon(nps.target_lump_sum_nominal_won);
  document.getElementById("kpi-nominal-gap").textContent = `물가 ${inp.inflation_rate_pct}% 반영 은퇴 시점 기준`;

  const tbody = document.getElementById("products-tbody");
  tbody.innerHTML = "";
  sim.products.forEach((p) => {
    const tagClass = p.payout_type === "확정기간형" ? "tag-fixed" : "tag-life";
    const row = document.createElement("tr");
    row.innerHTML = `
      <td><strong>${p.name}</strong><br /><small class="hint">${p.tax_deductible ? `연금소득세 ${p.pension_income_tax_pct}%` : "수령 시 비과세(0%)"}</small></td>
      <td><span class="tag ${tagClass}">${p.payout_type}</span><br /><small>${p.payout_years}년</small></td>
      <td><strong>${p.net_return_pct}%</strong><br /><small class="hint">수수료 ${p.fee_pct}%</small></td>
      <td><strong>${formatWon(p.required_monthly_won)}</strong>/월</td>
      <td>${formatWon(p.scenarios["10"].net_monthly_real_won)}<br /><small class="hint">환급 연 ${formatWon(p.scenarios["10"].annual_tax_refund_won)}</small></td>
      <td>${formatWon(p.scenarios["30"].net_monthly_real_won)}<br /><small class="hint">환급 연 ${formatWon(p.scenarios["30"].annual_tax_refund_won)}</small></td>
      <td>${formatWon(p.scenarios["50"].net_monthly_real_won)}<br /><small class="hint">환급 연 ${formatWon(p.scenarios["50"].annual_tax_refund_won)}</small></td>
    `;
    tbody.appendChild(row);
  });

  const alloc = sim.asset_allocation;
  document.getElementById("alloc-hint").textContent =
    `주식 ${alloc.stock_ratio}% : 채권 ${alloc.bond_ratio}% | 참고: KRX 코스피 최근 1년 실측 수익률 ${alloc.krx_kospi_1y_return_pct}% (변동성 ${alloc.krx_kospi_1y_vol_pct}%)`;
  document.getElementById("alloc-band-grid").innerHTML = `
    <div class="band-item">
      <span>보수적 시나리오 (연 ${alloc.conservative_rate_pct}%)</span>
      <strong>${formatWon(alloc.accum_30m_conservative_real)}</strong>
    </div>
    <div class="band-item highlight">
      <span>기본 기대 시나리오 (연 ${alloc.expected_net_pct}%)</span>
      <strong>${formatWon(alloc.accum_30m_base_real)}</strong>
    </div>
    <div class="band-item">
      <span>낙관적 시나리오 (연 ${alloc.optimistic_rate_pct}%)</span>
      <strong>${formatWon(alloc.accum_30m_optimistic_real)}</strong>
    </div>
  `;

  document.getElementById("ai-source-note").textContent =
    data.ai_source === "gemini"
      ? "Google Gemini API가 원자료 계산 수치를 바탕으로 생성한 맞춤형 전략 리포트입니다."
      : "기본 요약 리포트입니다. (.env에 GEMINI_API_KEY를 입력하면 Gemini AI 맞춤형 리포트가 생성됩니다.)";
  document.getElementById("ai-report-body").textContent = data.ai_report;

  const v = sim.verification;
  document.getElementById("verification-list").innerHTML = `
    <li><strong>국민연금공단 노령종류별 지급현황:</strong> ${v.nps_period}</li>
    <li><strong>통계청 생명표 기대여명:</strong> ${v.life_ref_year} 기준</li>
    <li><strong>금감원 연금저축 비교공시:</strong> ${v.pension_savings_rows}개 금융회사</li>
    <li><strong>연금저축보험 상품비교:</strong> ${v.insurance_products_count}개 상품 (평균 공시이율 ${v.insurance_avg_rate_pct}%)</li>
    <li><strong>퇴직연금 디폴트옵션:</strong> ${v.irp_products_count}개 포트폴리오</li>
    <li><strong>KRX 지수 시세:</strong> ${v.market_index_rows.toLocaleString()}건 (KRX 300 등락률 ${v.krx300_period_change_pct}%)</li>
  `;

  renderCharts(sim);
  if (emptyState) emptyState.classList.add("hidden");
  resultsSection.classList.remove("hidden");
  if (window.innerWidth <= 980) {
    resultsSection.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

function buildMarkdownReport(data) {
  const sim = data.simulation;
  const nps = sim.national_pension;
  const inp = sim.inputs;
  const rows = sim.products
    .map(
      (p) =>
        `| ${p.name} | ${p.payout_type} (${p.payout_years}년) | ${p.net_return_pct}% | ${p.required_monthly_won.toLocaleString()}원 | ${p.scenarios["30"].net_monthly_real_won.toLocaleString()}원 | ${p.scenarios["30"].annual_tax_refund_won.toLocaleString()}원 |`
    )
    .join("\n");

  return `# 청년 노후 연금 비교 시뮬레이션 리포트

## 1. 입력 조건 및 국민연금 진단
- 현재 나이: ${inp.current_age}세 → 은퇴 예정: ${inp.retire_age}세 (적립 기간 ${inp.years_to_retire}년)
- 국민연금 유형: ${nps.type} (월평균 ${nps.monthly_avg_won.toLocaleString()}원, 생활비 충족률 ${nps.coverage_pct}%)
- 기대여명(${inp.gender}): 은퇴 후 ${nps.life_expectancy_years}년
- 총 부족 자금(현재가치): ${nps.total_gap_today_won.toLocaleString()}원
- 물가(${inp.inflation_rate_pct}%) 반영 은퇴 시점 목표 목돈: ${nps.target_lump_sum_nominal_won.toLocaleString()}원

## 2. 4대 개인연금 상품 비교
| 상품명 | 수령방식 | 순수익률 | 필요 월납입액 | 월 30만 납입 세후 수령액 | 연 세액공제 환급 |
| :--- | :--- | :--- | :--- | :--- | :--- |
${rows}

## 3. AI 맞춤형 전략 리포트
${data.ai_report}
`;
}

copyBtn.addEventListener("click", async () => {
  if (!latestResponseData) return;
  try {
    await navigator.clipboard.writeText(buildMarkdownReport(latestResponseData));
    copyBtn.textContent = "복사 완료!";
    setTimeout(() => (copyBtn.textContent = "결과 복사"), 1800);
  } catch {
    showError("클립보드 복사에 실패했습니다. 브라우저 권한을 확인해 주세요.");
  }
});

downloadBtn.addEventListener("click", () => {
  if (!latestResponseData) return;
  const md = buildMarkdownReport(latestResponseData);
  const blob = new Blob([md], { type: "text/markdown;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "youth-pension-report.md";
  a.click();
  URL.revokeObjectURL(url);
});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  clearError();

  const payload = {
    current_age: Number(document.getElementById("current_age").value),
    retire_age: Number(document.getElementById("retire_age").value),
    gender: document.getElementById("gender").value,
    pension_type: document.getElementById("pension_type").value,
    target_monthly_expense: Number(document.getElementById("target_monthly_expense").value),
    salary_bracket: document.getElementById("salary_bracket").value,
    inflation_rate: Number(document.getElementById("inflation_rate").value),
    payout_years: Number(document.getElementById("payout_years").value),
    risk_profile: document.getElementById("risk_profile").value,
    stock_ratio: Number(document.getElementById("stock_ratio").value),
  };

  const clientErr = validateInputs(payload);
  if (clientErr) {
    showError(clientErr);
    return;
  }

  if (emptyState) emptyState.classList.add("hidden");
  loadingBox.classList.remove("hidden");
  resultsSection.classList.add("hidden");

  try {
    const res = await fetch("/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || "서버 응답 오류가 발생했습니다.");
    }
    renderResults(data);
  } catch (err) {
    showError(err.message || "분석 요청 중 오류가 발생했습니다.");
  } finally {
    loadingBox.classList.add("hidden");
  }
});
