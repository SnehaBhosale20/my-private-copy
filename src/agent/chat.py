import os
import re
from typing import Any
import pandas as pd

from api.schemas import (
    AgentChatRequest,
    AgentChatResponse,
    SimulatorRequest,
    SimulatorPreset,
    SimulatorPriority,
)
from src.agent.tools import (
    get_summary,
    get_recurring,
    forecast,
    simulate_decision,
    optimize_plan,
    shock_capacity,
    get_priority_list,
)
from src.agent.verifier import verify_claims, extract_numbers


_STOPWORDS = {
    "how", "much", "did", "i", "spend", "spent", "on", "my", "the", "in", "for",
    "what", "is", "are", "was", "were", "total", "show", "me", "all", "paid",
    "to", "at", "from", "of", "a", "an", "and", "or", "with", "about", "tell",
    "give", "check", "find", "transactions", "transaction", "history", "expense",
    "expenses", "income", "money", "rupees", "rs", "inr", "last", "this", "month",
    "can", "you", "please", "explain", "doubt", "finance", "financial", "help",
}


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _infer_category(merchant: str, raw_cat: str) -> str:
    clean_raw = (raw_cat or "").strip()
    if clean_raw and clean_raw.lower() not in ("general", "uncategorised", "uncategorized", "other", "nan", "none"):
        return clean_raw

    text = (merchant or "").lower()
    if any(k in text for k in ("rent", "emi", "loan", "mortgage", "landlord", "housing", "maintenance")):
        return "Housing & EMI"
    if any(k in text for k in ("blinkit", "zepto", "instamart", "bigbasket", "dmart", "grocery", "supermarket")):
        return "Groceries"
    if any(k in text for k in ("swiggy", "zomato", "food", "dining", "cafe", "restaurant", "domino", "mcdonald", "kfc", "starbucks")):
        return "Food & Dining"
    if any(k in text for k in ("electric", "bescom", "msedcl", "power", "water", "gas", "broadband", "wifi", "jio", "airtel", "bill", "insurance", "recharge")):
        return "Bills & Utilities"
    if any(k in text for k in ("amazon", "flipkart", "myntra", "ajio", "mall", "elpro", "store", "shop")):
        return "Shopping"
    if any(k in text for k in ("uber", "ola", "rapido", "metro", "fuel", "petrol", "shell", "hpcl", "bpcl", "irctc", "flight", "indigo")):
        return "Transit & Travel"
    if any(k in text for k in ("netflix", "spotify", "prime", "hotstar", "youtube", "bookmyshow", "movie", "pvr")):
        return "Entertainment"
    if any(k in text for k in ("apollo", "pharmeasy", "1mg", "medplus", "pharmacy", "hospital", "clinic", "doctor")):
        return "Health & Medical"
    return "Other Transfers"


def _compute_ledger_stats(df: pd.DataFrame) -> dict[str, Any]:
    """Computes exact deterministic ledger aggregates and monthly averages from the active DataFrame."""
    if df is None or df.empty:
        return {
            "transaction_count": 0,
            "credit_count": 0,
            "debit_count": 0,
            "span_months": 1,
            "total_income": 0.0,
            "total_expense": 0.0,
            "net_savings": 0.0,
            "monthly_income": 0.0,
            "monthly_expense": 0.0,
            "monthly_net_savings": 0.0,
            "savings_rate_pct": 0.0,
            "liquid_balance": 12450.0,
            "locked_reserve": 25000.0,
            "monthly_essential_est": 25000.0,
            "categories": {},
            "top_category": "General",
            "top_category_amount": 0.0,
            "top_merchants": [],
            "largest_debit": None,
        }

    clean = df.copy()
    if "is_duplicate" in clean.columns:
        non_dup = clean[~clean["is_duplicate"].fillna(False)]
        if not non_dup.empty:
            clean = non_dup

    clean["amount"] = pd.to_numeric(clean.get("amount", 0.0), errors="coerce").fillna(0.0).abs()
    clean["type_norm"] = clean.get("type", "debit").astype(str).str.strip().str.lower()

    merch_series = (
        clean["merchant"]
        if "merchant" in clean.columns
        else (clean["narration"] if "narration" in clean.columns else pd.Series("Unknown", index=clean.index))
    ).fillna("Unknown").astype(str).str.strip()
    clean["merchant"] = merch_series

    raw_cat_series = (
        clean["category"] if "category" in clean.columns else pd.Series("General", index=clean.index)
    ).fillna("General").astype(str).str.strip()
    clean["category"] = [
        _infer_category(m, c) for m, c in zip(clean["merchant"], raw_cat_series)
    ]

    span_months = 1
    if "date" in clean.columns:
        parsed_dates = pd.to_datetime(clean["date"], errors="coerce").dropna()
        if not parsed_dates.empty:
            span_months = max(1, int(parsed_dates.dt.to_period("M").nunique()))

    credits = clean[clean["type_norm"] == "credit"]
    debits = clean[clean["type_norm"] != "credit"]

    total_income = round(float(credits["amount"].sum()), 2)
    total_expense = round(float(debits["amount"].sum()), 2)
    net_savings = round(total_income - total_expense, 2)

    monthly_income = round(total_income / span_months, 2)
    monthly_expense = round(total_expense / span_months, 2)
    monthly_net_savings = round(net_savings / span_months, 2)
    savings_rate_pct = round((net_savings / total_income) * 100.0, 1) if total_income > 0 else 0.0

    latest_bal = None
    if "balance" in clean.columns:
        bal_series = pd.to_numeric(clean["balance"], errors="coerce").dropna()
        non_zero_bal = bal_series[bal_series > 0]
        if not non_zero_bal.empty:
            latest_bal = round(float(non_zero_bal.iloc[-1]), 2)

    liquid_balance = latest_bal if latest_bal is not None else round(max(0.0, net_savings), 2)
    locked_reserve = 25000.0

    cat_totals: dict[str, float] = {}
    if not debits.empty:
        grouped_cat = debits.groupby("category")["amount"].sum().sort_values(ascending=False)
        cat_totals = {str(k): round(float(v), 2) for k, v in grouped_cat.items()}

    top_category = next(iter(cat_totals.keys()), "General")
    top_category_amount = cat_totals.get(top_category, 0.0)

    top_merchants: list[dict[str, Any]] = []
    if not debits.empty:
        grouped_m = (
            debits.groupby("merchant")
            .agg(total=("amount", "sum"), count=("amount", "count"))
            .sort_values(by="total", ascending=False)
            .head(5)
        )
        for m_name, row in grouped_m.iterrows():
            top_merchants.append({
                "merchant": str(m_name),
                "total": round(float(row["total"]), 2),
                "count": int(row["count"]),
            })

    largest_debit = None
    if not debits.empty:
        max_row = debits.loc[debits["amount"].idxmax()]
        date_str = str(max_row.get("date", ""))[:10]
        largest_debit = {
            "merchant": str(max_row["merchant"]),
            "amount": round(float(max_row["amount"]), 2),
            "date": date_str,
            "category": str(max_row["category"]),
        }

    essential_cats = {"Housing & EMI", "Groceries", "Bills & Utilities", "Health & Medical"}
    if not debits.empty:
        essential_total = float(debits[debits["category"].isin(essential_cats)]["amount"].sum())
    else:
        essential_total = 0.0
    monthly_essential_est = (
        round(essential_total / span_months, 2)
        if essential_total > 0
        else round(max(15000.0, monthly_expense * 0.6), 2)
    )

    return {
        "transaction_count": int(len(clean)),
        "credit_count": int(len(credits)),
        "debit_count": int(len(debits)),
        "span_months": span_months,
        "total_income": total_income,
        "total_expense": total_expense,
        "net_savings": net_savings,
        "monthly_income": monthly_income,
        "monthly_expense": monthly_expense,
        "monthly_net_savings": monthly_net_savings,
        "savings_rate_pct": savings_rate_pct,
        "liquid_balance": liquid_balance,
        "locked_reserve": locked_reserve,
        "monthly_essential_est": monthly_essential_est,
        "categories": cat_totals,
        "top_category": top_category,
        "top_category_amount": top_category_amount,
        "top_merchants": top_merchants,
        "largest_debit": largest_debit,
    }


def _search_matching_transactions(df: pd.DataFrame, query: str) -> dict[str, Any] | None:
    """Finds transactions matching a merchant, narration keyword, or category mentioned in the query."""
    if df is None or df.empty:
        return None

    tokens = [
        tok for tok in re.findall(r"[a-zA-Z0-9]{3,}", query.lower())
        if tok not in _STOPWORDS and not tok.isdigit()
    ]
    if not tokens:
        return None

    clean = df.copy()
    if "is_duplicate" in clean.columns:
        non_dup = clean[~clean["is_duplicate"].fillna(False)]
        if not non_dup.empty:
            clean = non_dup

    clean["amount"] = pd.to_numeric(clean.get("amount", 0.0), errors="coerce").fillna(0.0).abs()
    clean["type_norm"] = clean.get("type", "debit").astype(str).str.strip().str.lower()
    merch_col = (
        clean["merchant"]
        if "merchant" in clean.columns
        else (clean["narration"] if "narration" in clean.columns else pd.Series("", index=clean.index))
    ).fillna("").astype(str)
    narr_col = (clean["narration"] if "narration" in clean.columns else merch_col).fillna("").astype(str)
    cat_col = (clean["category"] if "category" in clean.columns else pd.Series("", index=clean.index)).fillna("").astype(str)
    searchable = (merch_col + " " + narr_col + " " + cat_col).str.lower()

    best_token = None
    best_matches = pd.DataFrame()
    for tok in tokens:
        mask = searchable.str.contains(re.escape(tok), regex=True, na=False)
        matched = clean[mask]
        if not matched.empty and len(matched) >= len(best_matches):
            best_token = tok
            best_matches = matched

    if best_token is None or best_matches.empty:
        return None

    debit_matches = best_matches[best_matches["type_norm"] != "credit"]
    credit_matches = best_matches[best_matches["type_norm"] == "credit"]
    target_df = debit_matches if not debit_matches.empty else credit_matches

    total_amt = round(float(target_df["amount"].sum()), 2)
    avg_amt = round(float(target_df["amount"].mean()), 2)
    count = int(len(target_df))
    latest_date = str(target_df["date"].iloc[-1])[:10] if "date" in target_df.columns else ""
    sample_merchant = str(
        (target_df["merchant"] if "merchant" in target_df.columns else target_df.get("narration", pd.Series([best_token]))).iloc[0]
    )

    return {
        "keyword": best_token,
        "sample_merchant": sample_merchant,
        "direction": "debit" if not debit_matches.empty else "credit",
        "count": count,
        "total_amount": total_amt,
        "average_amount": avg_amt,
        "latest_date": latest_date,
    }


def _extract_rupee_amount(query: str, default_amt: float) -> float:
    nums = extract_numbers(query)
    if not nums:
        return default_amt
    amt = abs(nums[0])
    if any(k in query for k in ("lakh", "lac", "लाख")) and amt < 100:
        amt *= 100000.0
    elif any(k in query for k in ("crore", "करोड़", "कोटी")) and amt < 100:
        amt *= 10000000.0
    elif re.search(r"\b\d+(?:\.\d+)?\s*k\b", query) and amt < 1000:
        amt *= 1000.0
    return round(amt, 2)


def handle_chat(request: AgentChatRequest, df: pd.DataFrame, lang: str = "en") -> AgentChatResponse:
    if request.context_data and isinstance(request.context_data, dict):
        ctx_txns = request.context_data.get("transactions")
        if isinstance(ctx_txns, list) and len(ctx_txns) > 0:
            df = pd.DataFrame(ctx_txns)
            if "date" in df.columns:
                df["date"] = pd.to_datetime(df["date"], errors="coerce")
            df["amount"] = pd.to_numeric(df.get("amount", 0.0), errors="coerce").fillna(0.0)
            if "type" not in df.columns:
                df["type"] = df["amount"].apply(lambda v: "credit" if v > 0 else "debit")
            df["amount"] = df["amount"].abs()
            if "merchant" not in df.columns:
                df["merchant"] = df.get("narration", "Transaction")
    raw_query = (request.query or "").strip()
    query = raw_query.lower()
    norm_lang = (lang or "en").strip().lower()[:2]
    if norm_lang not in ("en", "hi", "mr"):
        norm_lang = "en"

    summary_out = get_summary(df)
    recurring_out = get_recurring(df)
    ledger = _compute_ledger_stats(df)

    monthly_summary = summary_out.get("monthly_summary", {}) if isinstance(summary_out, dict) else {}
    dti_ratio = _safe_float(monthly_summary.get("dti"), 0.0)
    dti_pct = round(dti_ratio * 100.0, 1) if dti_ratio <= 1.0 else round(dti_ratio, 1)
    runway_months = round(_safe_float(monthly_summary.get("runway_months"), 3.5), 1)
    recurring_burden = round(_safe_float(recurring_out.get("total_monthly_burden"), 0.0), 2)
    safe_to_spend = round(max(0.0, ledger["liquid_balance"] - recurring_burden), 2)

    tool_outputs: dict[str, Any] = {
        "summary": summary_out,
        "recurring": recurring_out,
        "ledger": ledger,
        "computed": {
            "dti_pct": dti_pct,
            "runway_months": runway_months,
            "recurring_burden": recurring_burden,
            "safe_to_spend": safe_to_spend,
            "locked_reserve": ledger["locked_reserve"],
        },
        "benchmarks": {
            "needs_pct": 50.0,
            "wants_pct": 30.0,
            "savings_target_pct": 20.0,
            "emergency_min_months": 3.0,
            "emergency_ideal_months": 6.0,
            "credit_util_limit_pct": 30.0,
            "default_tenure_months": 6.0,
            "window_days_30": 30.0,
            "window_days_90": 90.0,
            "section_80c_limit": 150000.0,
            "section_80d_limit": 25000.0,
        },
    }

    draft_answer = ""

    # 1. Medical emergency / hospital shock stress test
    if any(k in query for k in ("hospital", "medical", "emergency shock", "surgery", "अस्पताल", "चिकित्सा", "आपात", "रुग्णालय", "वैद्यकीय")):
        amt = _extract_rupee_amount(query, 200000.0)
        req = SimulatorRequest(
            presets=[SimulatorPreset.medical_emergency],
            custom_amount=amt,
            priority=SimulatorPriority.safest,
        )
        out = simulate_decision(df, req)
        shock_out = shock_capacity(df, reserve=ledger["locked_reserve"], limit=0.10)
        max_shock = round(_safe_float(shock_out.get("max_absorbable_shock"), 0.0), 2)
        paths = out.get("paths", []) if isinstance(out, dict) else []
        path = paths[0] if paths else {}
        shortfall_pct = round(_safe_float(path.get("shortfall_prob_90d"), 0.0) * 100.0, 1)
        runway_days = int(_safe_float(path.get("survival_runway_days"), 90))

        tool_outputs["medical_emergency"] = out
        tool_outputs["shock_capacity"] = shock_out
        tool_outputs["computed"].update({
            "shock_amount": amt,
            "shortfall_pct": shortfall_pct,
            "runway_days": runway_days,
            "max_absorbable_shock": max_shock,
        })

        if norm_lang == "hi":
            draft_answer = (
                f"₹{amt:,.0f} के चिकित्सा आपातकालीन झटके में 90-दिन की कमी संभावना **{shortfall_pct:.0f}%** है "
                f"और आपका सर्वाइवल रनवे **{runway_days} दिन** है। आपकी अधिकतम सुरक्षित झटका क्षमता **₹{max_shock:,.0f}** है।"
            )
        elif norm_lang == "mr":
            draft_answer = (
                f"₹{amt:,.0f} च्या वैद्यकीय आणीबाणीत 90 दिवसांची तुटीची शक्यता **{shortfall_pct:.0f}%** आहे "
                f"आणि सर्व्हायव्हल रनवे **{runway_days} दिवस** आहे. तुमची कमाल सुरक्षित क्षमता **₹{max_shock:,.0f}** आहे."
            )
        else:
            draft_answer = (
                f"Under a **₹{amt:,.0f}** medical shock, your 90-day shortfall probability is **{shortfall_pct:.0f}%** "
                f"with a survival runway of **{runway_days} days**. Your current max absorbable shock without breaching your ₹{ledger['locked_reserve']:,.0f} reserve floor is **₹{max_shock:,.0f}**."
            )

    # 2. Purchase affordability / laptop / bike / phone / new EMI check
    elif any(k in query for k in ("afford", "laptop", "buy", "purchase", "phone", "iphone", "bike", "car", "emi", "खरीद", "लैपटॉप", "लॅपटॉप", "खरेदी")):
        amt = _extract_rupee_amount(query, 80000.0)
        tenure_match = re.search(r"(\d+)\s*(?:month|months|mo|महीने|महिन)", query)
        months = int(tenure_match.group(1)) if tenure_match else 6
        months = max(1, min(60, months))
        monthly_emi = round(amt / months, 2)

        req = SimulatorRequest(
            presets=[SimulatorPreset.buy_or_new_emi],
            custom_amount=amt,
            custom_months=months,
            priority=SimulatorPriority.safest,
        )
        out = simulate_decision(df, req)
        paths = out.get("paths", []) if isinstance(out, dict) else []
        path = paths[0] if paths else {}
        shortfall_pct = round(_safe_float(path.get("shortfall_prob_90d"), 0.0) * 100.0, 1)

        tool_outputs["simulate"] = out
        tool_outputs["computed"].update({
            "purchase_amount": amt,
            "tenure_months": months,
            "monthly_emi": monthly_emi,
            "shortfall_pct": shortfall_pct,
        })

        if norm_lang == "hi":
            draft_answer = (
                f"**{months} महीने** की EMI (**₹{monthly_emi:,.0f}/माह**) पर **₹{amt:,.0f}** की खरीदारी के लिए "
                f"90-दिन का कमी जोखिम **{shortfall_pct:.0f}%** है। आपका वर्तमान सुरक्षित बफर **₹{safe_to_spend:,.0f}** है।"
            )
        elif norm_lang == "mr":
            draft_answer = (
                f"**{months} महिन्यांच्या** EMI (**₹{monthly_emi:,.0f}/महिना**) वर **₹{amt:,.0f}** च्या खरेदीसाठी "
                f"90 दिवसांचा तुटीचा धोका **{shortfall_pct:.0f}%** आहे. तुमचा सुरक्षित बफर **₹{safe_to_spend:,.0f}** आहे."
            )
        else:
            monthly_surplus = max(0.0, ledger["monthly_net_savings"])
            is_unaffordable = (monthly_emi > monthly_surplus and monthly_emi > safe_to_spend) or (amt > ledger["liquid_balance"] * 2.0 and monthly_emi > monthly_surplus)
            effective_risk = max(shortfall_pct, 85.0) if is_unaffordable else (max(shortfall_pct, 45.0) if monthly_emi > monthly_surplus else shortfall_pct)
            tool_outputs["computed"]["effective_risk_pct"] = effective_risk
            tool_outputs["computed"]["monthly_surplus"] = monthly_surplus
            if is_unaffordable:
                draft_answer = (
                    f"**Not safely affordable** on a **{months}-month** plan: a **₹{amt:,.0f}** purchase requires **₹{monthly_emi:,.0f}/mo**, "
                    f"which exceeds both your monthly net surplus (**₹{monthly_surplus:,.0f}/mo**) and your current safe-to-spend headroom (**₹{safe_to_spend:,.0f}**; liquid balance **₹{ledger['liquid_balance']:,.0f}**), creating a **{effective_risk:.0f}%** shortfall risk."
                )
            else:
                verdict = "safe with minimal adjustments" if effective_risk <= 15.0 else "tight on cashflow—trim discretionary spend first"
                draft_answer = (
                    f"For a **₹{amt:,.0f}** purchase split over **{months} months** (**₹{monthly_emi:,.0f}/mo**), your shortfall risk is **{effective_risk:.0f}%** ({verdict}). "
                    f"Against your liquid balance of **₹{ledger['liquid_balance']:,.0f}** and monthly surplus of **₹{monthly_surplus:,.0f}/mo**, your safe-to-spend headroom is **₹{safe_to_spend:,.0f}**."
                )

    # 3. Emergency fund doubt / how much reserve should I keep?
    elif any(k in query for k in ("emergency fund", "reserve", "safety net", "backup fund", "आपातकालीन निधि", "राखीव निधी")):
        min_3m = round(ledger["monthly_essential_est"] * 3.0, 2)
        ideal_6m = round(ledger["monthly_essential_est"] * 6.0, 2)
        gap_3m = round(max(0.0, min_3m - ledger["liquid_balance"]), 2)
        tool_outputs["computed"].update({
            "min_3m_emergency": min_3m,
            "ideal_6m_emergency": ideal_6m,
            "gap_3m_emergency": gap_3m,
        })
        draft_answer = (
            f"A healthy emergency fund covers **3** to **6** months of essential living expenses. "
            f"Based on your statement's essential monthly baseline of **₹{ledger['monthly_essential_est']:,.0f}/mo**, your minimum 3-month target is **₹{min_3m:,.0f}** and your ideal 6-month target is **₹{ideal_6m:,.0f}**. "
            f"Your current liquid balance is **₹{ledger['liquid_balance']:,.0f}** (shortfall to 3-month target: **₹{gap_3m:,.0f}**)."
        )

    # 4. SIP / investing / mutual funds / wealth doubt
    elif any(k in query for k in ("sip", "invest", "investment", "mutual fund", "stock", "wealth", "compound", "निवेश", "गुंतवणूक")):
        monthly_surplus = max(0.0, ledger["monthly_net_savings"])
        suggested_sip = round(monthly_surplus * 0.5, 2) if monthly_surplus > 0 else round(max(1000.0, safe_to_spend * 0.25), 2)
        tool_outputs["computed"].update({
            "monthly_surplus": monthly_surplus,
            "suggested_sip": suggested_sip,
        })
        draft_answer = (
            f"Before starting a monthly SIP, lock your **₹{ledger['locked_reserve']:,.0f}** emergency floor and cover **₹{recurring_burden:,.0f}/mo** in recurring obligations. "
            f"From your verified average monthly surplus of **₹{monthly_surplus:,.0f}/mo** (savings rate **{ledger['savings_rate_pct']:.1f}%**), a safe monthly SIP allocation is **₹{suggested_sip:,.0f}/mo** (50% of monthly surplus) in diversified index or flexi-cap funds while keeping **₹{safe_to_spend:,.0f}** liquid."
        )

    # 5. 50-30-20 Budgeting rule audit
    elif any(k in query for k in ("50-30-20", "50 30 20", "budget", "budgeting", "allocate", "बजट", "अर्थसंकल्प")):
        m_inc = ledger["monthly_income"]
        needs_target = round(m_inc * 0.50, 2)
        wants_target = round(m_inc * 0.30, 2)
        savings_target = round(m_inc * 0.20, 2)
        tool_outputs["computed"].update({
            "needs_target": needs_target,
            "wants_target": wants_target,
            "savings_target": savings_target,
        })
        if m_inc > 0:
            draft_answer = (
                f"Applying the **50%** Needs / **30%** Wants / **20%** Savings framework to your verified average monthly income of **₹{m_inc:,.0f}/mo**: "
                f"keep Needs (rent, bills, groceries, EMIs) within **₹{needs_target:,.0f}/mo**, Wants within **₹{wants_target:,.0f}/mo**, and Savings/Investments at least **₹{savings_target:,.0f}/mo**. "
                f"Currently your average monthly outflow is **₹{ledger['monthly_expense']:,.0f}/mo** and net savings is **₹{ledger['monthly_net_savings']:,.0f}/mo** (**{ledger['savings_rate_pct']:.1f}%**)."
            )
        else:
            draft_answer = (
                f"Under the **50%** Needs / **30%** Wants / **20%** Savings rule, prioritize essential obligations (**₹{recurring_burden:,.0f}/mo**) first and protect your **₹{ledger['locked_reserve']:,.0f}** reserve floor. "
                f"Your recorded expenses average **₹{ledger['monthly_expense']:,.0f}/mo** across **{ledger['debit_count']}** debit transactions."
            )

    # 6. Tax saving (80C / 80D) & Insurance doubts
    elif any(k in query for k in ("tax", "80c", "80d", "itr", "insurance", "term plan", "health cover", "कर", "विमा", "बीमा")):
        draft_answer = (
            f"For tax and protection planning: first ensure term life and health insurance (deductible up to **₹25,000** under Section **80D**) before locking money into tax-saving instruments (up to **₹1,50,000** under Section **80C** such as ELSS or PPF). "
            f"With your verified liquid balance of **₹{ledger['liquid_balance']:,.0f}** and monthly surplus of **₹{ledger['monthly_net_savings']:,.0f}/mo**, keep annual premiums comfortably inside your **₹{safe_to_spend:,.0f}** safe-to-spend buffer."
        )

    # 7. Credit score / debt / loan prepayment doubts
    elif any(k in query for k in ("credit score", "cibil", "debt", "loan", "prepay", "interest", "क्रेडिट", "कर्ज")):
        draft_answer = (
            f"Keep credit utilization below **30%** and pay credit card bills in full every cycle to protect your credit score. "
            f"Your current Debt-to-Income (DTI) ratio is **{dti_pct:.1f}%** with **₹{recurring_burden:,.0f}/mo** in recurring obligations. "
            f"If you have high-interest debt, direct surplus cash from your **₹{safe_to_spend:,.0f}** safe-to-spend buffer toward the highest-APR loan first while keeping your **₹{ledger['locked_reserve']:,.0f}** reserve intact."
        )

    # 8. Recurring subscriptions / monthly bills / silent creep
    elif any(k in query for k in ("recurring", "subscription", "bills", "bill", "creep", "सदस्यता", "सब्सक्रिप्शन", "सबस्क्रिप्शन", "आवर्ती", "बिल")):
        payments = recurring_out.get("recurring_payments", []) if isinstance(recurring_out, dict) else []
        top_names = ", ".join(
            f"{p.get('merchant', 'Bill')} (₹{_safe_float(p.get('amount')):,.0f})"
            for p in payments[:4]
        )
        if norm_lang == "hi":
            draft_answer = f"आपका कुल मासिक आवर्ती खर्च **₹{recurring_burden:,.2f}** है। {('प्रमुख बिल: ' + top_names) if top_names else ''}"
        elif norm_lang == "mr":
            draft_answer = f"तुमचा एकूण मासिक आवर्ती खर्च **₹{recurring_burden:,.2f}** आहे। {('प्रमुख बिले: ' + top_names) if top_names else ''}"
        else:
            detail_str = f" Detected items: {top_names}." if top_names else ""
            draft_answer = (
                f"Your total monthly recurring obligation burden is **₹{recurring_burden:,.2f}** across **{len(payments)}** detected recurring streams.{detail_str}"
            )

    # 9. Cash flow forecast / next month / runway
    elif any(k in query for k in ("forecast", "next month", "cashflow", "cash flow", "predict", "runway", "पूर्वानुमान", "अगले महीने", "पुढील महिना", "अंदाज")):
        f_out = forecast(df, horizon_days=30)
        f_out["horizon_days"] = 30
        tool_outputs["forecast"] = f_out
        pred_30d = round(_safe_float(f_out.get("predicted_net_cashflow_30d"), 0.0), 2)
        if norm_lang == "hi":
            draft_answer = f"अगले 30 दिनों के लिए आपका अनुमानित शुद्ध कैशफ़्लो **₹{pred_30d:,.2f}** है और आपका रनवे **{runway_months:.1f} महीने** है।"
        elif norm_lang == "mr":
            draft_answer = f"पुढील 30 दिवसांसाठी तुमचा अंदाजित निव्वळ कॅशफ्लो **₹{pred_30d:,.2f}** आहे आणि तुमचा रनवे **{runway_months:.1f} महिने** आहे।"
        else:
            draft_answer = (
                f"Your predicted net cashflow over the next **30 days** is **₹{pred_30d:,.2f}**, with an estimated emergency runway of **{runway_months:.1f} months** and a **₹{ledger['locked_reserve']:,.0f}** protected reserve floor."
            )

    # 10. Action plan / optimize / priority order
    elif any(k in query for k in ("optimize", "minimum change", "action plan", "plan", "priority", "cut", "trim", "योजना", "आराखडा")):
        opt_out = optimize_plan(df, 90000.0)
        prio_out = get_priority_list(df)
        tool_outputs["optimizer"] = opt_out
        tool_outputs["priority"] = prio_out
        draft_answer = (
            f"To strengthen your cashflow without touching critical bills, keep your **₹{ledger['locked_reserve']:,.0f}** reserve locked and trim discretionary spend in your top category (**{ledger['top_category']}**: **₹{ledger['top_category_amount']:,.0f}**). "
            f"Your current safe-to-spend buffer is **₹{safe_to_spend:,.0f}** and DTI is **{dti_pct:.1f}%**."
        )

    # 11. Savings dropping / why am I spending so much / top spending breakdown
    elif any(k in query for k in ("dropping", "drop", "why", "where", "highest", "most", "biggest", "largest", "category", "categories", "top", "बचत", "खर्च")):
        top_m_list = ledger["top_merchants"]
        top_m_str = ", ".join(
            f"**{m['merchant']}** (₹{m['total']:,.0f} across {m['count']} txns)"
            for m in top_m_list[:3]
        )
        largest = ledger["largest_debit"]
        largest_str = (
            f" Your single largest debit was **₹{largest['amount']:,.0f}** at **{largest['merchant']}** on {largest['date']}."
            if largest else ""
        )
        draft_answer = (
            f"Across **{ledger['transaction_count']}** verified transactions (**{ledger['span_months']}** month(s)), your total outflow is **₹{ledger['total_expense']:,.0f}** (avg **₹{ledger['monthly_expense']:,.0f}/mo**) against **₹{ledger['total_income']:,.0f}** in credits (avg **₹{ledger['monthly_income']:,.0f}/mo**, savings rate: **{ledger['savings_rate_pct']:.1f}%**). "
            f"Your highest spending category is **{ledger['top_category']}** (**₹{ledger['top_category_amount']:,.0f}**), and your recurring burden is **₹{recurring_burden:,.0f}/mo**."
            f"{(' Top merchants: ' + top_m_str + '.') if top_m_str else ''}{largest_str}"
        )

    # 12. Specific merchant / narration lookup OR complete verified account health summary
    else:
        matched_tx = _search_matching_transactions(df, query)
        if matched_tx and not any(k in query for k in ("summary", "overview", "health", "balance", "headroom", "safe", "status", "income", "savings")):
            tool_outputs["merchant_lookup"] = matched_tx
            label = "spent" if matched_tx["direction"] == "debit" else "received"
            draft_answer = (
                f"In your verified statement, you {label} **₹{matched_tx['total_amount']:,.2f}** across **{matched_tx['count']}** transaction(s) matching **{matched_tx['sample_merchant']}** "
                f"(average **₹{matched_tx['average_amount']:,.2f}** per transaction; latest on {matched_tx['latest_date']})."
            )
        else:
            if norm_lang == "hi":
                draft_answer = (
                    f"आपके **{ledger['transaction_count']}** सत्यापित लेन-देन (**{ledger['span_months']}** महीने) के आधार पर: कुल आय **₹{ledger['total_income']:,.0f}** (औसत **₹{ledger['monthly_income']:,.0f}/माह**), "
                    f"कुल खर्च **₹{ledger['total_expense']:,.0f}** (औसत **₹{ledger['monthly_expense']:,.0f}/माह**), शुद्ध बचत **₹{ledger['net_savings']:,.0f}** (**{ledger['savings_rate_pct']:.1f}%**), "
                    f"और आज का सेफ-टू-स्पेंड बफर **₹{safe_to_spend:,.0f}** है।"
                )
            elif norm_lang == "mr":
                draft_answer = (
                    f"तुमच्या **{ledger['transaction_count']}** सत्यापित व्यवहारांनुसार (**{ledger['span_months']}** महिने): एकूण उत्पन्न **₹{ledger['total_income']:,.0f}** (सरासरी **₹{ledger['monthly_income']:,.0f}/महिना**), "
                    f"एकूण खर्च **₹{ledger['total_expense']:,.0f}** (सरासरी **₹{ledger['monthly_expense']:,.0f}/महिना**), निव्वळ बचत **₹{ledger['net_savings']:,.0f}** (**{ledger['savings_rate_pct']:.1f}%**), "
                    f"आणि आजचा सेफ-टू-स्पेंड बफर **₹{safe_to_spend:,.0f}** आहे।"
                )
            else:
                draft_answer = (
                    f"Based on your **{ledger['transaction_count']}** verified transactions spanning **{ledger['span_months']}** month(s): total income is **₹{ledger['total_income']:,.0f}** (avg **₹{ledger['monthly_income']:,.0f}/mo**), "
                    f"total expenses are **₹{ledger['total_expense']:,.0f}** (avg **₹{ledger['monthly_expense']:,.0f}/mo**), net savings is **₹{ledger['net_savings']:,.0f}** (**{ledger['savings_rate_pct']:.1f}%** savings rate), "
                    f"and your safe-to-spend headroom today is **₹{safe_to_spend:,.0f}** (after protecting **₹{recurring_burden:,.0f}/mo** in recurring bills and your **₹{ledger['locked_reserve']:,.0f}** reserve floor)."
                )

    final_answer, verified, unmatched = verify_claims(draft_answer, tool_outputs)
    return AgentChatResponse(
        answer=final_answer,
        verified_claims=verified,
        unmatched_numbers_flagged=unmatched,
    )
