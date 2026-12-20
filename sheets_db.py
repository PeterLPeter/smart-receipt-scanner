import uuid
from typing import Any
import gspread
import pandas as pd
from google.oauth2.service_account import Credentials

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

def get_client(service_account_info: dict[str, Any]) -> gspread.Client:
    creds_info = dict(service_account_info)
    private_key = creds_info.get("private_key")
    if isinstance(private_key, str):
        # Convert literal escaped sequences like \\n or \n into real newlines
        normalised_key = private_key.replace("\\\\n", "\n").replace("\\n", "\n").strip()
        creds_info["private_key"] = normalised_key
    creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
    return gspread.authorize(creds)

def load_worksheet_df(sheet_id: str, tab_name: str, service_account_info: dict[str, Any]) -> pd.DataFrame:
    client = get_client(service_account_info)
    ws = client.open_by_key(sheet_id).worksheet(tab_name)
    records = ws.get_all_records()
    return pd.DataFrame(records)

def is_duplicate_receipt(
    df_receipts: pd.DataFrame, date: str, time: str, store: str, grand_total: float
) -> bool:
    if df_receipts.empty:
        return False
    required = {"date", "store", "grand_total"}
    if not required.issubset(df_receipts.columns):
        return False

    matches = df_receipts[
        (df_receipts["date"].astype(str).str.strip() == str(date).strip())
        & (df_receipts["store"].astype(str).str.lower().str.strip() == str(store).lower().strip())
        & (pd.to_numeric(df_receipts["grand_total"], errors="coerce").round(2) == round(float(grand_total), 2))
    ]
    if time and "time" in df_receipts.columns:
        time_matches = matches[matches["time"].astype(str).str.strip() == str(time).strip()]
        if not time_matches.empty:
            return True
    return not matches.empty

def save_receipt_bundle(
    sheet_id: str,
    service_account_info: dict[str, Any],
    header: dict[str, Any],
    items_df: pd.DataFrame,
) -> str:
    client = get_client(service_account_info)
    sh = client.open_by_key(sheet_id)

    receipt_id = f"RCP-{uuid.uuid4().hex[:8].upper()}"

    ws_receipts = sh.worksheet("Receipts")
    ws_receipts.append_row(
        [
            receipt_id,
            header.get("date", ""),
            header.get("time", ""),
            header.get("store", ""),
            header.get("payment_method", "Unknown"),
            header.get("receipt_category", "Other"),
            float(header.get("subtotal", 0.0)),
            float(header.get("discount_total", 0.0)),
            float(header.get("vat_amount", 0.0)),
            float(header.get("grand_total", 0.0)),
            header.get("currency", "NAD"),
        ],
        value_input_option="USER_ENTERED",
    )

    ws_items = sh.worksheet("Line_Items")
    item_rows = []
    for _, row in items_df.iterrows():
        item_rows.append(
            [
                receipt_id,
                header.get("date", ""),
                header.get("store", ""),
                str(row.get("raw_item_name", "")),
                str(row.get("standard_name", "")),
                str(row.get("brand", "Unknown")),
                str(row.get("item_category", "Other")),
                float(row.get("quantity", 1.0)),
                float(row.get("unit_price", 0.0)),
                float(row.get("discount", 0.0)),
                float(row.get("total_price", 0.0)),
            ]
        )
    if item_rows:
        ws_items.append_rows(item_rows, value_input_option="USER_ENTERED")

    ws_budget = sh.worksheet("Budget_Feed")
    description = f"{header.get('store', '')} — {header.get('receipt_category', 'Other')}"
    ws_budget.append_row(
        [
            header.get("date", ""),
            description,
            header.get("receipt_category", "Other"),
            float(header.get("grand_total", 0.0)),
            "Receipt Scanner",
        ],
        value_input_option="USER_ENTERED",
    )

    return receipt_id
