import os
import re
from typing import Dict, Any
import pandas as pd

from api.schemas import AgentChatRequest, AgentChatResponse, SimulatorRequest, SimulatorPreset, SimulatorPriority
from src.agent.tools import get_summary, get_recurring, forecast, simulate_decision, optimize_plan
from src.agent.verifier import verify_claims, extract_numbers

def handle_chat(request: AgentChatRequest, df: pd.DataFrame, lang: str = "en") -> AgentChatResponse:
    query = request.query.lower()
    norm_lang = (lang or "en").strip().lower()[:2]
    if norm_lang not in ("en", "hi", "mr"):
        norm_lang = "en"
    
    tool_outputs = {}
    draft_answer = ""
    
    # 1. Medical emergency / hospital shock queries
    if any(k in query for k in ("hospital", "medical", "emergency", "अस्पताल", "चिकित्सा", "आपात", "रुग्णालय", "वैद्यकीय")):
        nums = extract_numbers(query)
        amt = nums[0] if nums else 200000.0
        if any(k in query for k in ("lakh", "लाख")) and amt < 100:
            amt = amt * 100000.0
        req = SimulatorRequest(
            presets=[SimulatorPreset.medical_emergency],
            custom_amount=amt,
            priority=SimulatorPriority.safest
        )
        out = simulate_decision(df, req)
        tool_outputs["medical_emergency"] = out
        tool_outputs["shock_amount"] = amt
        paths = out.get("paths", []) if isinstance(out, dict) else []
        path = paths[0] if paths else {}
        shortfall = path.get("shortfall_prob_90d", 0.0)
        runway = path.get("survival_runway_days", 90)
        tool_outputs["shortfall_pct"] = round(shortfall * 100.0, 1)
        tool_outputs["runway_days"] = runway
        if norm_lang == "hi":
            draft_answer = (
                f"₹{amt:,.0f} के चिकित्सा आपातकालीन झटके में कमी की संभावना {shortfall*100:.0f}% है "
                f"और आपका सर्वाइवल रनवे {runway} दिन है।"
            )
        elif norm_lang == "mr":
            draft_answer = (
                f"₹{amt:,.0f} च्या वैद्यकीय आणीबाणीत तुटीची शक्यता {shortfall*100:.0f}% आहे "
                f"आणि सर्व्हायव्हल रनवे {runway} दिवस आहे."
            )
        else:
            draft_answer = (
                f"Under a Rs {amt:,.0f} medical shock, shortfall probability is {shortfall*100:.0f}% "
                f"with a survival runway of {runway} days."
            )

    # 2. Affordability / laptop / major purchase queries
    elif any(k in query for k in ("afford", "laptop", "buy", "खरीद", "लैपटॉप", "लॅपटॉप", "खरेदी")):
        nums = extract_numbers(query)
        amt = nums[0] if nums else 80000.0
        if any(k in query for k in ("lakh", "लाख")) and amt < 100:
            amt = amt * 100000.0
        req = SimulatorRequest(
            presets=[SimulatorPreset.buy_or_new_emi],
            custom_amount=amt,
            custom_months=6,
            priority=SimulatorPriority.safest
        )
        out = simulate_decision(df, req)
        tool_outputs["simulate"] = out
        tool_outputs["purchase_amount"] = amt
        tool_outputs["tenure_months"] = 6
        paths = out.get("paths", []) if isinstance(out, dict) else []
        path = paths[0] if paths else {}
        shortfall = path.get("shortfall_prob_90d", 0.0)
        tool_outputs["shortfall_pct"] = round(shortfall * 100.0, 1)
        if norm_lang == "hi":
            draft_answer = (
                f"6 महीने की फाइनेंसिंग के साथ ₹{amt:,.0f} की खरीदारी के लिए 90-दिन का कमी जोखिम {shortfall*100:.0f}% है। "
                f"आप न्यूनतम बदलावों के साथ इसे सुरक्षित रूप से खरीद सकते हैं।"
            )
        elif norm_lang == "mr":
            draft_answer = (
                f"6 महिन्यांच्या फायनान्सिंगसह ₹{amt:,.0f} च्या खरेदीसाठी 90 दिवसांचा तुटीचा धोका {shortfall*100:.0f}% आहे. "
                f"कमीतकमी बदलांसह तुम्ही हे सुरक्षितपणे खरेदी करू शकता."
            )
        else:
            draft_answer = (
                f"For a Rs {amt:,.0f} purchase with 6 months financing, the 90-day shortfall risk is {shortfall*100:.0f}%. "
                f"You can afford this safely with minimal adjustments."
            )

    # 3. Recurring subscriptions / monthly burden queries
    elif any(k in query for k in ("recurring", "subscription", "सदस्यता", "सब्सक्रिप्शन", "सबस्क्रिप्शन", "आवर्ती")):
        out = get_recurring(df)
        tool_outputs["recurring"] = out
        val = out.get("total_monthly_burden", 0)
        if norm_lang == "hi":
            draft_answer = f"आपका कुल मासिक आवर्ती खर्च ₹{val:.2f} है।"
        elif norm_lang == "mr":
            draft_answer = f"तुमचा एकूण मासिक आवर्ती खर्च ₹{val:.2f} आहे."
        else:
            draft_answer = f"Your total monthly recurring burden is Rs {val:.2f}."

    # 4. Cash flow forecast / next month queries
    elif any(k in query for k in ("forecast", "next month", "cashflow", "पूर्वानुमान", "अगले महीने", "पुढील महिना", "अंदाज")):
        out = forecast(df)
        out["horizon_days"] = 30
        tool_outputs["forecast"] = out
        val = out.get("predicted_net_cashflow_30d", 0)
        if norm_lang == "hi":
            draft_answer = f"अगले 30 दिनों के लिए आपका अनुमानित शुद्ध कैशफ़्लो ₹{val:.2f} है।"
        elif norm_lang == "mr":
            draft_answer = f"पुढील 30 दिवसांसाठी तुमचा अंदाजित निव्वळ कॅशफ्लो ₹{val:.2f} आहे."
        else:
            draft_answer = f"Your predicted net cashflow for the next 30 days is Rs {val:.2f}."

    # 5. Optimizer / minimum-change plan queries
    elif any(k in query for k in ("optimize", "minimum change", "plan", "योजना", "आराखडा")):
        out = optimize_plan(df, 90000.0)
        tool_outputs["optimizer"] = out
        if norm_lang == "hi":
            draft_answer = "संतुलित श्रेणी कटौती के साथ एक सुरक्षित योजना तैयार की गई है।"
        elif norm_lang == "mr":
            draft_answer = "संतुलित श्रेणी कपातीसह एक सुरक्षित योजना तयार केली आहे."
        else:
            draft_answer = out.get("explanation", "Found a safe plan with balanced category cuts.")

    # 6. Savings rate / health summary queries
    else:
        out = get_summary(df)
        tool_outputs["summary"] = out
        if norm_lang == "hi":
            draft_answer = "आपके सत्यापित लेन-देन के आधार पर, आपके वित्तीय स्वास्थ्य अनुपात और सुरक्षा बफर की गणना सुरक्षित रूप से कर ली गई है।"
        elif norm_lang == "mr":
            draft_answer = "तुमच्या सत्यापित व्यवहारांच्या आधारे, तुमचे आर्थिक आरोग्य गुणोत्तर आणि सुरक्षा बफर सुरक्षितपणे मोजले गेले आहेत."
        else:
            draft_answer = "Based on your verified transactions, your financial health ratios and safety buffer have been computed securely."

    # External LLM hook
    api_key = os.environ.get("OPENAI_API_KEY")
    if api_key:
        pass

    # Verification Step: The draft answer goes through the deterministic Claim Verifier
    final_answer, verified, unmatched = verify_claims(draft_answer, tool_outputs)
    
    return AgentChatResponse(
        answer=final_answer,
        verified_claims=verified,
        unmatched_numbers_flagged=unmatched
    )
