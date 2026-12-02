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
const overrideBox = document.getElementById("active-override-box");
const overrideText = document.getElementById("active-override-text");
const resetOverrideBtn = document.getElementById("reset-override-btn");
const productSearchInput = document.getElementById("product-search-input");
const productSearchClear = document.getElementById("product-search-clear");
const productSearchStatus = document.getElementById("product-search-status");

let cashflowChartInstance = null;
let requiredChartInstance = null;
let sectorChartInstance = null;
let refundCurveChartInstance = null;
let indexLineChartInstance = null;
let latestResponseData = null;

let selectedIrpProduct = "";
let selectedFundProduct = "";
let selectedInsProduct = "";
let activeProductTab = "tab-irp";
let searchTimer = null;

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

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderMarkdownHtml(md) {
  const lines = escapeHtml(md).split(/\r?\n/);
  let html = "";
  let inList = false;

  const formatInline = (text) =>
    text.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`(.+?)`/g, "<code>$1</code>");

  lines.forEach((raw) => {
    const line = raw.trim();
    if (!line) {
      if (inList) {
        html += "</ul>";
        inList = false;
      }
      return;
    }
    if (line.startsWith("### ")) {
      if (inList) { html += "</ul>"; inList = false; }
      html += `<h3>${formatInline(line.slice(4))}</h3>`;
    } else if (line.startsWith("#### ") || line.startsWith("## ")) {
      if (inList) { html += "</ul>"; inList = false; }
      const offset = line.startsWith("#### ") ? 5 : 3;
      html += `<h4>${formatInline(line.slice(offset))}</h4>`;
    } else if (line.startsWith("&gt; ")) {
      if (inList) { html += "</ul>"; inList = false; }
      html += `<blockquote>${formatInline(line.slice(5))}</blockquote>`;
    } else if (line.startsWith("- ") || line.startsWith("* ")) {
      if (!inList) {
        html += "<ul>";
        inList = true;
      }
      html += `<li>${formatInline(line.slice(2))}</li>`;
    } else {
      if (inList) { html += "</ul>"; inList = false; }
      html += `<p>${formatInline(line)}</p>`;
    }
  });
  if (inList) html += "</ul>";
  return html || "<p>리포트 내용이 없습니다.</p>";
}

function clearError() {
  errorBox.textContent = "";
  errorBox.classList.add("hidden");
}

function updateOverrideUI() {
  const parts = [];
  if (selectedIrpProduct) parts.push(`IRP: ${selectedIrpProduct}`);
  if (selectedFundProduct) parts.push(`펀드·ETF: ${selectedFundProduct}`);
  if (selectedInsProduct) parts.push(`보험: ${selectedInsProduct}`);
  if (parts.length > 0) {
    overrideText.textContent = `적용 중인 실제 상품 → ${parts.join(" / ")}`;
    overrideBox.classList.remove("hidden");
  } else {
    overrideBox.classList.add("hidden");
  }
}

resetOverrideBtn.addEventListener("click", () => {
  selectedIrpProduct = "";
  selectedFundProduct = "";
  selectedInsProduct = "";
  updateOverrideUI();
  runAnalysis();
});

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
  selectedIrpProduct = "";
  updateOverrideUI();
});

// 탭 전환
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
    btn.classList.add("active");
    activeProductTab = btn.dataset.tab;
    document.getElementById(activeProductTab).classList.remove("hidden");
    executeProductSearch();
  });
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
      scales: { y: { title: { display: true, text: "월 납입액 (만 원)" } } },
    },
  });

  // 권역별 장기 수익률 비교 차트
  const sec = sim.market_insights.sector_comparison;
  if (sectorChartInstance) sectorChartInstance.destroy();
  sectorChartInstance = new Chart(document.getElementById("sectorChart"), {
    type: "bar",
    data: {
      labels: sec.horizons,
      datasets: [
        { label: "자산운용·증권 평균 (%)", data: sec.fund_returns, backgroundColor: "#1a56db" },
        { label: "생명·손해보험 평균 (%)", data: sec.ins_returns, backgroundColor: "#0e9f6e" },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { title: { display: true, text: "연평균 수익률 (%)" } } },
    },
  });

  // 연금저축보험 경과기간별 해약환급률 곡선
  const curve = sim.market_insights.insurance_refund_curve;
  if (refundCurveChartInstance) refundCurveChartInstance.destroy();
  refundCurveChartInstance = new Chart(document.getElementById("refundCurveChart"), {
    type: "line",
    data: {
      labels: curve.map((c) => `${c.years}년`),
      datasets: [
        {
          label: "평균 해약환급률 (%)",
          data: curve.map((c) => c.avg_refund_rate),
          borderColor: "#d97706",
          backgroundColor: "rgba(217, 119, 6, 0.12)",
          fill: true,
          tension: 0.25,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { title: { display: true, text: "환급률 (%)" } } },
    },
  });

  // 선택한 KRX/KOSPI 지수 1년 추이 라인 차트
  const alloc = sim.asset_allocation;
  if (indexLineChartInstance) indexLineChartInstance.destroy();
  indexLineChartInstance = new Chart(document.getElementById("indexLineChart"), {
    type: "line",
    data: {
      labels: alloc.index_dates,
      datasets: [
        {
          label: `${alloc.selected_index} 종가 추이`,
          data: alloc.index_closes,
          borderColor: "#1a56db",
          backgroundColor: "rgba(26, 86, 219, 0.08)",
          fill: true,
          pointRadius: 1.5,
          tension: 0.15,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { ticks: { maxTicksLimit: 8 } },
        y: { title: { display: true, text: "지수 (pt)" } },
      },
    },
  });
}

function renderIrpRows(items) {
  const irpTbody = document.getElementById("top-irp-tbody");
  irpTbody.innerHTML = "";
  if (!items.length) {
    irpTbody.innerHTML = `<tr><td colspan="7" class="hint">검색 결과가 없습니다. 다른 키워드로 입력해 보세요.</td></tr>`;
    return;
  }
  items.forEach((item) => {
    const isSelected = selectedIrpProduct === item.product;
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><strong>${escapeHtml(item.product)}</strong></td>
      <td>${escapeHtml(item.provider)}</td>
      <td>${escapeHtml(item.product_type)}<br /><small class="hint">${escapeHtml(item.principal_guaranteed)}</small></td>
      <td>${item.ret_1y !== null ? item.ret_1y + "%" : "-"}</td>
      <td>${item.ret_3y_cum !== null ? item.ret_3y_cum + "%" : "-"}<br /><small class="hint">(연 ${item.ret_3y_ann}%)</small></td>
      <td>${item.fee}%</td>
      <td><button type="button" class="btn btn-secondary btn-xs apply-irp-btn" data-name="${escapeHtml(item.product)}">${isSelected ? "적용중" : "이 상품 적용"}</button></td>
    `;
    irpTbody.appendChild(tr);
  });

  irpTbody.querySelectorAll(".apply-irp-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      selectedIrpProduct = btn.dataset.name;
      updateOverrideUI();
      runAnalysis();
    });
  });
}

function renderFundRows(items) {
  const fundTbody = document.getElementById("top-fund-tbody");
  fundTbody.innerHTML = "";
  if (!items.length) {
    fundTbody.innerHTML = `<tr><td colspan="8" class="hint">검색 결과가 없습니다. 다른 키워드(예: S&amp;P500, 나스닥, TDF, 배당)로 입력해 보세요.</td></tr>`;
    return;
  }
  items.forEach((f) => {
    const isSelected = selectedFundProduct === f.product;
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><strong>${escapeHtml(f.product)}</strong></td>
      <td>${escapeHtml(f.company)}</td>
      <td>${escapeHtml(f.fund_type)}<br /><small class="hint">${escapeHtml(f.risk_grade)}</small></td>
      <td>${f.aum_eok.toLocaleString()}억</td>
      <td>${f.ret_1y !== null ? f.ret_1y + "%" : "-"}<br /><small class="hint">(3년 ${f.ret_3y !== null ? f.ret_3y + "%" : "-"})</small></td>
      <td><strong>${f.ret_5y !== null ? f.ret_5y + "%" : f.applied_return_pct + "% (" + f.ret_basis + ")"}</strong></td>
      <td>${f.fee}%</td>
      <td><button type="button" class="btn btn-secondary btn-xs apply-fund-btn" data-name="${escapeHtml(f.product)}">${isSelected ? "적용중" : "이 상품 적용"}</button></td>
    `;
    fundTbody.appendChild(tr);
  });

  fundTbody.querySelectorAll(".apply-fund-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      selectedFundProduct = btn.dataset.name;
      updateOverrideUI();
      runAnalysis();
    });
  });
}

function renderInsRows(items) {
  const insTbody = document.getElementById("top-ins-tbody");
  insTbody.innerHTML = "";
  if (!items.length) {
    insTbody.innerHTML = `<tr><td colspan="7" class="hint">검색 결과가 없습니다. 다른 키워드로 입력해 보세요.</td></tr>`;
    return;
  }
  items.forEach((ins) => {
    const isSelected = selectedInsProduct === ins.product;
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${escapeHtml(ins.company)}</td>
      <td><strong>${escapeHtml(ins.product)}</strong></td>
      <td><strong>${ins.declared_rate}%</strong></td>
      <td>${ins.refund_1y !== null ? ins.refund_1y + "%" : "-"}</td>
      <td>${ins.refund_10y !== null ? ins.refund_10y + "%" : "-"}</td>
      <td>${ins.refund_15y !== null ? ins.refund_15y + "%" : "-"}</td>
      <td><button type="button" class="btn btn-secondary btn-xs apply-ins-btn" data-name="${escapeHtml(ins.product)}">${isSelected ? "적용중" : "이 상품 적용"}</button></td>
    `;
    insTbody.appendChild(tr);
  });

  insTbody.querySelectorAll(".apply-ins-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      selectedInsProduct = btn.dataset.name;
      updateOverrideUI();
      runAnalysis();
    });
  });
}

function updateSearchStatusText(isFiltered, shownCount, totalMatches, totalCount) {
  if (!productSearchStatus) return;
  if (isFiltered) {
    productSearchStatus.textContent = `검색 결과 ${totalMatches.toLocaleString()}건 중 상위 ${shownCount}개 표시 (전체 ${totalCount.toLocaleString()}개)`;
  } else {
    productSearchStatus.textContent = `TOP ${shownCount} 표시 중 (전체 ${totalCount.toLocaleString()}개 검색 가능)`;
  }
}

async function executeProductSearch() {
  if (!latestResponseData) return;
  const mi = latestResponseData.simulation.market_insights;
  const tabKey = activeProductTab.replace("tab-", "");
  const q = productSearchInput ? productSearchInput.value.trim() : "";

  if (productSearchClear) {
    productSearchClear.classList.toggle("hidden", !q);
  }

  if (!q) {
    if (tabKey === "irp") {
      renderIrpRows(mi.top_irp_products);
      updateSearchStatusText(false, mi.top_irp_products.length, mi.counts.irp, mi.counts.irp);
    } else if (tabKey === "fund") {
      renderFundRows(mi.top_fund_products);
      updateSearchStatusText(false, mi.top_fund_products.length, mi.counts.fund, mi.counts.fund);
    } else {
      renderInsRows(mi.top_insurance_products);
      updateSearchStatusText(false, mi.top_insurance_products.length, mi.counts.ins, mi.counts.ins);
    }
    return;
  }

  try {
    const params = new URLSearchParams({
      tab: tabKey,
      q,
      risk_level: mi.irp_risk_level,
      limit: "20",
    });
    const res = await fetch(`/api/products/search?${params.toString()}`);
    if (!res.ok) return;
    const data = await res.json();
    if (tabKey === "irp") renderIrpRows(data.items);
    else if (tabKey === "fund") renderFundRows(data.items);
    else renderInsRows(data.items);
    updateSearchStatusText(true, data.items.length, data.total_matches, data.total_count);
  } catch (err) {
    console.error("상품 검색 오류:", err);
  }
}

if (productSearchInput) {
  productSearchInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(executeProductSearch, 200);
  });
}

if (productSearchClear) {
  productSearchClear.addEventListener("click", () => {
    productSearchInput.value = "";
    executeProductSearch();
  });
}

function renderTopProducts(mi) {
  document.getElementById("top-products-hint").textContent =
    `현재 성향(${mi.irp_risk_level}) 기준 TOP 10 공시 상품입니다. 검색창에서 전체 상품(${mi.counts.fund.toLocaleString()}개 펀드·ETF 포함)을 찾아 '이 상품 적용'을 눌러보세요.`;

  renderIrpRows(mi.top_irp_products);
  renderFundRows(mi.top_fund_products);
  renderInsRows(mi.top_insurance_products);

  if (productSearchInput && productSearchInput.value.trim()) {
    executeProductSearch();
  } else {
    const tabKey = activeProductTab.replace("tab-", "");
    const countMap = {
      irp: [mi.top_irp_products.length, mi.counts.irp],
      fund: [mi.top_fund_products.length, mi.counts.fund],
      ins: [mi.top_insurance_products.length, mi.counts.ins],
    };
    const [shown, total] = countMap[tabKey] || [10, 0];
    updateSearchStatusText(false, shown, total, total);
  }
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
  document.getElementById("kpi-nominal-gap").textContent = `한국은행 물가안정목표 연 ${inp.inflation_rate_pct}% 자동 반영`;

  // 초보자용 한눈에 보는 결론 배너
  const best30 = sim.products.reduce((best, cur) =>
    cur.scenarios["30"].net_monthly_real_won > best.scenarios["30"].net_monthly_real_won ? cur : best
  );
  const gapTxt = nps.monthly_gap_today_won > 0
    ? `국민연금만으로는 매달 약 <strong>${formatWon(nps.monthly_gap_today_won)}</strong>이 부족해요.`
    : `국민연금만으로도 희망 생활비를 <strong>100%</strong> 충당할 수 있어요!`;
  document.getElementById("summary-callout-text").innerHTML =
    `${gapTxt} 여기에 <strong>${best30.name}</strong>으로 매달 <strong>30만 원</strong>씩 추가 납입하면 ` +
    `은퇴 후 국민연금과 합쳐 월 <strong>${formatWon(best30.scenarios["30"].total_monthly_real_won)}</strong>(생활비의 <strong>${best30.scenarios["30"].total_coverage_pct}%</strong>)을 받을 수 있고, ` +
    `매년 연말정산에서 약 <strong>${formatWon(best30.scenarios["30"].annual_tax_refund_won)}</strong>을 돌려받아요.`;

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

  renderTopProducts(sim.market_insights);

  const alloc = sim.asset_allocation;
  document.getElementById("alloc-hint").textContent =
    `선택 지수: ${alloc.selected_index} (${alloc.index_category}) | 자산배분 주식 ${alloc.stock_ratio}% : 채권 ${alloc.bond_ratio}%`;

  document.getElementById("index-metrics-row").innerHTML = `
    <div class="metric-pill"><span>최근 종가</span><strong>${alloc.index_last_close.toLocaleString()} pt</strong></div>
    <div class="metric-pill"><span>1년 실측 수익률</span><strong>${alloc.index_1y_return_pct}%</strong></div>
    <div class="metric-pill"><span>1년 연환산 변동성</span><strong>${alloc.index_1y_vol_pct}%</strong></div>
    <div class="metric-pill"><span>1년 최대낙폭 (MDD)</span><strong style="color: var(--danger);">${alloc.index_mdd_1y_pct}%</strong></div>
  `;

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
    "수치 계산이 완료되었습니다. Gemini AI 전략 리포트를 불러오는 중입니다...";
  document.getElementById("ai-report-body").textContent = "AI가 맞춤형 전략 리포트를 작성 중입니다... (다른 차트와 표를 먼저 확인하실 수 있습니다.)";

  const v = sim.verification;
  document.getElementById("verification-list").innerHTML = `
    <li><strong>국민연금공단 노령종류별 지급현황:</strong> ${v.nps_period}</li>
    <li><strong>통계청 생명표 기대여명:</strong> ${v.life_ref_year} 기준</li>
    <li><strong>금감원 연금저축 비교공시:</strong> ${v.pension_savings_rows}개 금융회사</li>
    <li><strong>연금저축펀드·ETF 상품공시:</strong> ${v.fund_products_count.toLocaleString()}개 상품</li>
    <li><strong>연금저축보험 상품비교:</strong> ${v.insurance_products_count}개 상품 (평균 공시이율 ${v.insurance_avg_rate_pct}%)</li>
    <li><strong>퇴직연금 디폴트옵션:</strong> ${v.irp_products_count}개 포트폴리오</li>
    <li><strong>KRX 지수 시세:</strong> ${v.market_index_rows.toLocaleString()}건 (KRX 300 등락률 ${v.krx300_period_change_pct}%)</li>
    <li><strong>물가상승률 기준:</strong> 한국은행 물가안정목표 연 ${inp.inflation_rate_pct}% 고정 적용</li>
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
- 선택 기준 지수: ${inp.selected_index}
- 총 부족 자금(현재가치): ${nps.total_gap_today_won.toLocaleString()}원
- 물가(${inp.inflation_rate_pct}%) 반영 은퇴 시점 목표 목돈: ${nps.target_lump_sum_nominal_won.toLocaleString()}원

## 2. 4대 개인연금 상품 비교
| 상품명 | 수령방식 | 순수익률 | 필요 월납입액 | 월 30만 납입 세후 수령액 | 연 세액공제 환급 |
| :--- | :--- | :--- | :--- | :--- | :--- |
${rows}

## 3. AI 맞춤형 전략 리포트
${data.ai_report || "(AI 리포트 생성 중)"}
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

async function runAnalysis() {
  clearError();

  const payload = {
    current_age: Number(document.getElementById("current_age").value),
    retire_age: Number(document.getElementById("retire_age").value),
    gender: document.getElementById("gender").value,
    pension_type: document.getElementById("pension_type").value,
    target_monthly_expense: Number(document.getElementById("target_monthly_expense").value),
    salary_bracket: document.getElementById("salary_bracket").value,
    payout_years: Number(document.getElementById("payout_years").value),
    risk_profile: document.getElementById("risk_profile").value,
    stock_ratio: Number(document.getElementById("stock_ratio").value),
    selected_index: document.getElementById("selected_index").value,
    selected_irp_product: selectedIrpProduct,
    selected_fund_product: selectedFundProduct,
    selected_ins_product: selectedInsProduct,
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
    data.ai_report = "";
    renderResults(data);
    loadingBox.classList.add("hidden");

    // 2단계: AI 리포트만 비동기로 별도 요청
    fetchAiReport(data.simulation);
  } catch (err) {
    showError(err.message || "분석 요청 중 오류가 발생했습니다.");
    loadingBox.classList.add("hidden");
  }
}

async function fetchAiReport(simulation) {
  try {
    const res = await fetch("/ai-report", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ simulation }),
    });
    const aiData = await res.json();
    if (!res.ok) {
      throw new Error(aiData.error || "AI 리포트 생성 실패");
    }
    if (latestResponseData) {
      latestResponseData.ai_report = aiData.ai_report;
      latestResponseData.ai_source = aiData.ai_source;
    }
    document.getElementById("ai-source-note").textContent =
      aiData.ai_source === "gemini"
        ? "Google Gemini API가 9개 CSV 원자료 수치와 추천 상품을 바탕으로 생성한 전략 리포트입니다."
        : "기본 요약 리포트입니다. (.env에 GEMINI_API_KEY를 입력하면 Gemini AI 맞춤형 리포트가 생성됩니다.)";
    document.getElementById("ai-report-body").innerHTML = renderMarkdownHtml(aiData.ai_report);
  } catch (err) {
    document.getElementById("ai-source-note").textContent = "AI 리포트 생성 중 오류가 발생했습니다.";
    document.getElementById("ai-report-body").textContent = err.message || "잠시 후 다시 시도해 주세요.";
  }
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  runAnalysis();
});
