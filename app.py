import pandas as pd
import streamlit as st
from gemini_parser import ReceiptCategory, parse_receipt_image
from sheets_db import is_duplicate_receipt, load_worksheet_df, save_receipt_bundle

st.set_page_config(page_title="Smart Receipt Scanner", page_icon="🧾", layout="centered")

st.markdown(
    """
    <style>
    .stButton > button { width: 100%; border-radius: 10px; padding: 0.65rem 1rem; font-weight: 600; }
    [data-testid="stMetricValue"] { font-size: 1.35rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

GEMINI_API_KEY = st.secrets.get("GEMINI_API_KEY", "")
SHEET_ID = st.secrets.get("SHEET_ID", "")
GCP_SERVICE_ACCOUNT = dict(st.secrets.get("gcp_service_account", {}))

CATEGORIES: list[ReceiptCategory] = [
    "Groceries",
    "Takeaway & Dining",
    "Fuel & Transport",
    "Household & Utilities",
    "Health & Pharmacy",
    "Clothing & Personal Care",
    "Electronics & Tech",
    "Education & Stationery",
    "Entertainment & Leisure",
    "Other",
]

st.title("Smart Receipt Scanner")
st.caption("Snap a receipt, verify line items, compare prices across shops and sync to your budget.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

tab_scan, tab_compare, tab_list = st.tabs(["Scan", "Compare", "Shopping List"])

with tab_scan:
    mode = st.radio("Capture method", ["Upload / Phone Camera", "Live Browser Camera"], horizontal=True)
    if mode == "Upload / Phone Camera":
        photo = st.file_uploader("Choose or take a receipt photo", type=["jpg", "jpeg", "png", "webp"])
    else:
        photo = st.camera_input("Take a picture of your receipt")

    if photo is not None:
        image_bytes = photo.getvalue()
        st.image(image_bytes, caption="Receipt preview", use_container_width=True)

        if st.button("Extract Receipt Data", type="primary"):
            with st.spinner("Reading receipt with Gemini..."):
                try:
                    parsed = parse_receipt_image(image_bytes, GEMINI_API_KEY)
                    st.session_state["parsed_header"] = {
                        "date": parsed.date,
                        "time": parsed.time,
                        "store": parsed.store,
                        "payment_method": parsed.payment_method,
                        "receipt_category": parsed.receipt_category,
                        "subtotal": parsed.subtotal,
                        "discount_total": parsed.discount_total,
                        "vat_amount": parsed.vat_amount,
                        "grand_total": parsed.grand_total,
                        "currency": parsed.currency,
                    }
                    st.session_state["parsed_items"] = pd.DataFrame([i.model_dump() for i in parsed.items])
                except Exception as exc:
                    st.error(f"Extraction failed: {exc}")

    if "parsed_header" in st.session_state and "parsed_items" in st.session_state:
        st.divider()
        st.subheader("Verify & Edit Before Saving")
        h = st.session_state["parsed_header"]

        with st.container(border=True):
            h["store"] = st.text_input("Store", value=h["store"])
            c1, c2 = st.columns(2)
            h["date"] = c1.text_input("Date (YYYY-MM-DD)", value=h["date"])
            h["time"] = c2.text_input("Time (HH:MM)", value=h["time"])

            cat_idx = CATEGORIES.index(h["receipt_category"]) if h["receipt_category"] in CATEGORIES else len(CATEGORIES) - 1
            h["receipt_category"] = st.selectbox("Category", CATEGORIES, index=cat_idx)

            c3, c4, c5 = st.columns(3)
            h["payment_method"] = c3.text_input("Payment", value=h["payment_method"])
            h["currency"] = c4.text_input("Currency", value=h["currency"])
            h["grand_total"] = c5.number_input("Grand Total", value=float(h["grand_total"]), step=0.01)

        edited_items = st.data_editor(
            st.session_state["parsed_items"],
            num_rows="dynamic",
            use_container_width=True,
            key="receipt_items_editor",
        )

        if st.button("Save to Google Sheets & Budget Feed", type="primary"):
            try:
                existing_receipts = load_worksheet_df(SHEET_ID, "Receipts", GCP_SERVICE_ACCOUNT)
                if is_duplicate_receipt(existing_receipts, h["date"], h["time"], h["store"], h["grand_total"]):
                    st.warning("Possible duplicate receipt detected (same date, store and total).")
                receipt_id = save_receipt_bundle(SHEET_ID, GCP_SERVICE_ACCOUNT, h, edited_items)
                st.success(f"Saved as {receipt_id}. Your Budget_Feed tab is updated.")
                del st.session_state["parsed_header"]
                del st.session_state["parsed_items"]
            except Exception as exc:
                st.error(f"Could not save: {exc}")

with tab_compare:
    st.subheader("Price Comparison Across Shops")
    try:
        items_df = load_worksheet_df(SHEET_ID, "Line_Items", GCP_SERVICE_ACCOUNT)
        if items_df.empty:
            st.info("No line items saved yet. Scan a receipt first.")
        else:
            items_df["unit_price"] = pd.to_numeric(items_df["unit_price"], errors="coerce")
            products = sorted(items_df["standard_name"].dropna().astype(str).unique().tolist())
            selected = st.selectbox("Choose a product", products)
            sub = items_df[items_df["standard_name"] == selected].copy()

            summary = (
                sub.groupby("store", as_index=False)
                .agg(
                    avg_unit_price=("unit_price", "mean"),
                    min_unit_price=("unit_price", "min"),
                    purchases=("unit_price", "count"),
                )
                .sort_values("min_unit_price")
            )
            cheapest_store = summary.iloc[0]["store"]
            cheapest_price = summary.iloc[0]["min_unit_price"]
            st.metric("Lowest Recorded Shop", f"{cheapest_store}", f"{cheapest_price:.2f} unit price")
            st.dataframe(summary, use_container_width=True, hide_index=True)
            st.dataframe(sub[["date", "store", "brand", "quantity", "unit_price", "discount", "total_price"]], use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load price history: {exc}")

with tab_list:
    st.subheader("Smart Shopping List Builder")
    try:
        items_df = load_worksheet_df(SHEET_ID, "Line_Items", GCP_SERVICE_ACCOUNT)
        if items_df.empty:
            st.info("Scan a few receipts from different stores to generate recommendations.")
        else:
            items_df["unit_price"] = pd.to_numeric(items_df["unit_price"], errors="coerce")
            best_by_item = (
                items_df.sort_values("unit_price")
                .groupby("standard_name", as_index=False)
                .first()[["standard_name", "store", "unit_price"]]
            )
            chosen = st.multiselect("Select items for your weekly/monthly list", best_by_item["standard_name"].tolist())
            if chosen:
                plan = best_by_item[best_by_item["standard_name"].isin(chosen)].copy()
                plan["qty"] = 1
                edited_plan = st.data_editor(plan, num_rows="fixed", use_container_width=True, hide_index=True)
                edited_plan["est_total"] = pd.to_numeric(edited_plan["unit_price"], errors="coerce") * pd.to_numeric(edited_plan["qty"], errors="coerce")
                st.metric("Estimated Total", f"{edited_plan['est_total'].sum():.2f}")
    except Exception as exc:
        st.error(f"Could not build list: {exc}")
