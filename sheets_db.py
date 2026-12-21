from datetime import date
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
        creds_info["private_key"] = (
            private_key.replace("\\\\n", "\n").replace("\\n", "\n").strip()
        )
    creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
    return gspread.authorize(creds)

def load_worksheet_df(
    sheet_id: str, tab_name: str, service_account_info: dict[str, Any]
) -> pd.DataFrame:
    client = get_client(service_account_info)
    ws = client.open_by_key(sheet_id).worksheet(tab_name)
    records = ws.get_all_records()
    return pd.DataFrame(records)

def create_custom_list(
    sheet_id: str,
    service_account_info: dict[str, Any],
    list_name: str,
    description: str = "",
    target_budget: float = 0.0,
    currency: str = "NAD",
) -> None:
    client = get_client(service_account_info)
    ws = client.open_by_key(sheet_id).worksheet("Lists")
    ws.append_row(
        [
            list_name.strip(),
            description.strip(),
            round(float(target_budget), 2),
            currency.strip() or "NAD",
            date.today().isoformat(),
        ],
        value_input_option="USER_ENTERED",
    )

def update_line_item_list(
    sheet_id: str,
    service_account_info: dict[str, Any],
    row_index_1_based: int,
    list_name: str,
) -> None:
    client = get_client(service_account_info)
    ws = client.open_by_key(sheet_id).worksheet("Line_Items")
    headers = ws.row_values(1)
    if "list_name" not in headers:
        col_idx = len(headers) + 1
        ws.update_cell(1, col_idx, "list_name")
    else:
        col_idx = headers.index("list_name") + 1
    ws.update_cell(row_index_1_based, col_idx, list_name.strip())

def is_duplicate_receipt(
    df_receipts: pd.DataFrame, date_str: str, time_str: str, store: str, grand_total: float
) -> bool:
    if df_receipts.empty:
        return False
    required = {"date", "store", "grand_total"}
    if not required.issubset(df_receipts.columns):
        return False

    matches = df_receipts[
        (df_receipts["date"].astype(str).str.strip() == str(date_str).strip())
        & (df_receipts["store"].astype(str).str.lower().str.strip() == str(store).lower().strip())
        & (pd.to_numeric(df_receipts["grand_total"], errors="coerce").round(2) == round(float(grand_total), 2))
    ]
    if time_str and "time" in df_receipts.columns:
        time_matches = matches[matches["time"].astype(str).str.strip() == str(time_str).strip()]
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
    receipt_id = header.get("receipt_id") or f"RCP-{uuid.uuid4().hex[:8].upper()}"
    purpose = str(header.get("purpose", "Personal"))
    default_list = str(header.get("default_list_name", "Unassigned"))
    sync_to_budget = bool(header.get("sync_to_budget", True))

    computed_total = 0.0
    computed_discount = 0.0
    if not items_df.empty:
        qty = pd.to_numeric(items_df.get("quantity", 1.0), errors="coerce").fillna(1.0)
        up = pd.to_numeric(items_df.get("unit_price", 0.0), errors="coerce").fillna(0.0)
        disc = pd.to_numeric(items_df.get("discount", 0.0), errors="coerce").fillna(0.0)
        tot = pd.to_numeric(items_df.get("total_price", qty * up - disc), errors="coerce").fillna(qty * up - disc)
        computed_discount = float(disc.sum())
        computed_total = float(tot.sum())

    grand_total = float(header.get("grand_total") or computed_total)
    discount_total = float(header.get("discount_total") or computed_discount)
    subtotal = float(header.get("subtotal") or (grand_total + discount_total))

    ws_receipts = sh.worksheet("Receipts")
    ws_receipts.append_row(
        [
            receipt_id,
            str(header.get("date", "")),
            str(header.get("time", "")),
            str(header.get("store", "")),
            str(header.get("branch_address", "")),
            str(header.get("city_town", "")),
            str(header.get("country", "")),
            str(header.get("phone", "")),
            str(header.get("vat_number", "")),
            str(header.get("invoice_number", "")),
            str(header.get("cashier", "")),
            str(header.get("payment_method", "Unknown")),
            str(header.get("receipt_category", "Other")),
            purpose,
            round(subtotal, 2),
            round(discount_total, 2),
            round(float(header.get("vat_amount", 0.0)), 2),
            round(grand_total, 2),
            str(header.get("currency", "NAD")),
            str(header.get("image_ref", "")),
            "Yes" if sync_to_budget else "No",
        ],
        value_input_option="USER_ENTERED",
    )

    ws_items = sh.worksheet("Line_Items")
    item_rows = []
    for _, row in items_df.iterrows():
        q = float(pd.to_numeric(row.get("quantity", 1.0), errors="coerce") or 1.0)
        u = float(pd.to_numeric(row.get("unit_price", 0.0), errors="coerce") or 0.0)
        d = float(pd.to_numeric(row.get("discount", 0.0), errors="coerce") or 0.0)
        t_raw = pd.to_numeric(row.get("total_price", None), errors="coerce")
        t = float(t_raw) if pd.notna(t_raw) and float(t_raw) != 0.0 else round(q * u - d, 2)
        item_rows.append(
            [
                receipt_id,
                str(header.get("date", "")),
                str(header.get("store", "")),
                str(row.get("raw_item_name", "")),
                str(row.get("standard_name", "") or row.get("raw_item_name", "")),
                str(row.get("brand", "Unknown")),
                str(row.get("item_category", "Other")),
                str(row.get("pack_size", "")),
                q,
                u,
                d,
                t,
                str(row.get("purpose", purpose) or purpose),
                str(row.get("notes", "")),
                str(row.get("list_name", default_list) or default_list),
            ]
        )
    if item_rows:
        ws_items.append_rows(item_rows, value_input_option="USER_ENTERED")

    if sync_to_budget:
        ws_budget = sh.worksheet("Budget_Feed")
        description = f"{header.get('store', '')} — {header.get('receipt_category', 'Other')}"
        ws_budget.append_row(
            [
                str(header.get("date", "")),
                description,
                str(header.get("receipt_category", "Other")),
                round(grand_total, 2),
                "Receipt Scanner",
                purpose,
            ],
            value_input_option="USER_ENTERED",
        )

    return receipt_id

def save_single_item(
    sheet_id: str,
    service_account_info: dict[str, Any],
    item_data: dict[str, Any],
) -> str:
    client = get_client(service_account_info)
    sh = client.open_by_key(sheet_id)
    receipt_id = item_data.get("receipt_id") or f"MAN-{uuid.uuid4().hex[:8].upper()}"
    qty = float(item_data.get("quantity", 1.0))
    unit_price = float(item_data.get("unit_price", 0.0))
    discount = float(item_data.get("discount", 0.0))
    total_price = round(float(item_data.get("total_price") or (qty * unit_price - discount)), 2)

    ws_items = sh.worksheet("Line_Items")
    ws_items.append_row(
        [
            receipt_id,
            str(item_data.get("date", "")),
            str(item_data.get("store", "")),
            str(item_data.get("raw_item_name", "")),
            str(item_data.get("standard_name", "") or item_data.get("raw_item_name", "")),
            str(item_data.get("brand", "Unknown")),
            str(item_data.get("item_category", "Other")),
            str(item_data.get("pack_size", "")),
            qty,
            unit_price,
            discount,
            total_price,
            str(item_data.get("purpose", "Personal")),
            str(item_data.get("notes", "")),
            str(item_data.get("list_name", "Unassigned")),
        ],
        value_input_option="USER_ENTERED",
    )

    if item_data.get("sync_to_budget", False):
        ws_budget = sh.worksheet("Budget_Feed")
        ws_budget.append_row(
            [
                str(item_data.get("date", "")),
                f"{item_data.get('store', '')} — {item_data.get('standard_name', '')}",
                str(item_data.get("item_category", "Other")),
                total_price,
                "Manual Item",
                str(item_data.get("purpose", "Personal")),
            ],
            value_input_option="USER_ENTERED",
        )
    return receipt_id
