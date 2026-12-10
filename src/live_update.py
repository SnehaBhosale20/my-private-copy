import uuid
from api.schemas import LiveTransactionRequest, LiveTransactionResponse, DataState
from api.storage import store_transactions
from src.categoriser import categorise_transaction


def process_live_transaction(
    request: LiveTransactionRequest,
    session_id: str = "demo",
) -> LiveTransactionResponse:
    tx = request.transaction
    effective_session = (session_id or "demo").strip() or "demo"

    if tx.category and tx.category.strip() and tx.category.strip().lower() != "uncategorised":
        cat = tx.category.strip()
        conf = 1.0
        needs_review = False
        why = "user selected category"
    else:
        cat, conf, needs_review, why = categorise_transaction(tx.description)

    state = DataState.needs_review if needs_review else DataState.ok
    tx_id = f"live-{uuid.uuid4().hex[:12]}"
    tx_type = str(tx.transaction_type or "debit").strip().lower()
    if tx_type not in ("debit", "credit"):
        tx_type = "debit"

    record = {
        "id": tx_id,
        "date": tx.date.isoformat(),
        "narration": tx.description.strip(),
        "merchant": tx.description.strip(),
        "amount": float(tx.amount),
        "type": tx_type,
        "category": cat,
        "category_confidence": float(conf),
        "needs_review": bool(needs_review),
        "why_tooltip": why,
        "reviewed": False,
        "priority": "Low",
        "balance": 0.0,
    }

    store_transactions(effective_session, [record])

    return LiveTransactionResponse(
        transaction_id=tx_id,
        categorised_as=cat,
        confidence=float(conf),
        state=state,
        updated_twin=None,
        updated_simulation=None,
    )
