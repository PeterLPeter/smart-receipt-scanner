from datetime import date, timedelta
import pandas as pd
import streamlit as st
from gemini_parser import PurposeTag, ReceiptCategory, parse_receipt_image
from sheets_db import (
    is_duplicate_receipt,
    load_worksheet_df,
    save_receipt_bundle,
    save_single_item,
)

st.set_page_config(page_title="Smart Receipt Scanner", page_icon="🧾", layout="wide")

st.markdown(
    """
    <style>
    .stButton > button { width: 100%; border-radius: 10px; padding: 0.65rem 1rem; font-weight: 600; }
    [data-testid="stMetricValue"] { font-size: 1.3rem; }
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

PURPOSES: list[PurposeTag] = ["Personal", "Shared/Household", "Reimbursable/Work"]

@st.cache_data(ttl=60, show_spinner=False)
def cached_load(tab_name: str) -> pd.DataFrame:
    return load_worksheet_df(SHEET_ID, tab_name, GCP_SERVICE_ACCOUNT)

def clear_all_caches() -> None:
    st.cache_data.clear()

def filter_search_sort(df: pd.DataFrame, key_prefix: str) -> pd.DataFrame:
    if df.empty:
        return df

    c1, c2, c3 = st.columns([2, 1.2, 1])
    search_q = c1.text_input("Search all columns", key=f"{key_prefix}_search", placeholder="Store, item, brand, city, phone, VAT...")
    sort_col = c2.selectbox("Sort by column", list(df.columns), key=f"{key_prefix}_sort_col")
    sort_asc = c3.selectbox("Order", ["Descending", "Ascending"], key=f"{key_prefix}_sort_ord") == "Ascending"

    out = df.copy()

    with st.expander("Filter columns", expanded=False):
        filter_cols = st.multiselect("Choose columns to filter", list(out.columns), key=f"{key_prefix}_fcols")
        for col in filter_cols:
            vals = sorted(out[col].dropna().astype(str).unique().tolist())
            if vals:
                chosen = st.multiselect(f"Filter: {col}", vals, key=f"{key_prefix}_f_{col}")
                if chosen:
                    out = out[out[col].astype(str).isin(chosen)]

    if search_q.strip():
        q = search_q.strip().lower()
        mask = out.astype(str).apply(lambda col: col.str.lower().str.contains(q, na=False)).any(axis=1)
        out = out[mask]

    if sort_col in out.columns:
        out = out.sort_values(by=sort_col, ascending=sort_asc, na_position="last")
    return out

st.title("Smart Receipt Scanner")
st.caption("Capture receipts, manage items, view your live database, compare prices and track budgets.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

if st.button("Refresh Data from Google Sheets", help="Pulls latest edits made directly in Receipt_Tracker_DB"):
    clear_all_caches()
    st.rerun()

tab_scan, tab_add, tab_db, tab_compare, tab_list, tab_budget = st.tabs(
    ["Scan", "Add Manually", "Database", "Compare & Alerts", "Shopping List", "Budgets"]
)

# ---------------- TAB 1: SCAN ----------------
with tab_scan:
    mode = st.radio("Capture method", ["Upload / Phone Camera", "Live Browser Camera"], horizontal=True)
    photo = (
        st.file_uploader("Choose or take a receipt photo", type=["jpg", "jpeg", "png", "webp"])
        if mode == "Upload / Phone Camera"
        else st.camera_input("Take a picture of your receipt")
    )

    if photo is not None:
        image_bytes = photo.getvalue()
        st.image(image_bytes, caption="Receipt preview", use_container_width=True)

        if st.button("Extract Receipt Data", type="primary"):
            with st.spinner("Reading full receipt details with Gemini..."):
                try:
                    parsed = parse_receipt_image(image_bytes, GEMINI_API_KEY)
                    st.session_state["parsed_header"] = parsed.model_dump(exclude={"items"})
                    st.session_state["parsed_header"]["image_ref"] = getattr(photo, "name", "")
                    st.session_state["parsed_header"]["sync_to_budget"] = True
                    st.session_state["parsed_items"] = pd.DataFrame([i.model_dump() for i in parsed.items])
                except Exception as exc:
                    st.error(f"Extraction failed: {exc}")

    if "parsed_header" in st.session_state and "parsed_items" in st.session_state:
        st.divider()
        st.subheader("Verify & Edit Before Saving")
        h = st.session_state["parsed_header"]

        with st.container(border=True):
            c1, c2, c3 = st.columns(3)
            h["store"] = c1.text_input("Store", value=h.get("store", ""))
            h["date"] = c2.text_input("Date (YYYY-MM-DD)", value=h.get("date", ""))
            h["time"] = c3.text_input("Time (HH:MM)", value=h.get("time", ""))

            c4, c5, c6 = st.columns(3)
            h["branch_address"] = c4.text_input("Branch / Address", value=h.get("branch_address", ""))
            h["city_town"] = c5.text_input("City / Town", value=h.get("city_town", ""))
            h["country"] = c6.text_input("Country", value=h.get("country", ""))

            c7, c8, c9 = st.columns(3)
            h["phone"] = c7.text_input("Phone", value=h.get("phone", ""))
            h["vat_number"] = c8.text_input("VAT / Tax No.", value=h.get("vat_number", ""))
            h["invoice_number"] = c9.text_input("Invoice / Receipt No.", value=h.get("invoice_number", ""))

            c10, c11, c12 = st.columns(3)
            h["cashier"] = c10.text_input("Cashier / Server", value=h.get("cashier", ""))
            h["payment_method"] = c11.text_input("Payment Method", value=h.get("payment_method", "Unknown"))
            h["currency"] = c12.text_input("Currency", value=h.get("currency", "NAD"))

            c13, c14, c15 = st.columns(3)
            cat_idx = CATEGORIES.index(h.get("receipt_category")) if h.get("receipt_category") in CATEGORIES else len(CATEGORIES) - 1
            h["receipt_category"] = c13.selectbox("Category", CATEGORIES, index=cat_idx)
            purp_idx = PURPOSES.index(h.get("purpose")) if h.get("purpose") in PURPOSES else 0
            h["purpose"] = c14.selectbox("Purpose", PURPOSES, index=purp_idx)
            h["sync_to_budget"] = c15.toggle("Sync to Budget Feed", value=bool(h.get("sync_to_budget", True)))

        edited_items = st.data_editor(
            st.session_state["parsed_items"],
            num_rows="dynamic",
            use_container_width=True,
            key="receipt_items_editor",
        )

        # Auto-calculate live totals from edited line items
        if not edited_items.empty:
            qty_s = pd.to_numeric(edited_items.get("quantity", 1.0), errors="coerce").fillna(1.0)
            up_s = pd.to_numeric(edited_items.get("unit_price", 0.0), errors="coerce").fillna(0.0)
            disc_s = pd.to_numeric(edited_items.get("discount", 0.0), errors="coerce").fillna(0.0)
            tot_s = pd.to_numeric(edited_items.get("total_price", qty_s * up_s - disc_s), errors="coerce").fillna(qty_s * up_s - disc_s)
            live_disc = float(disc_s.sum())
            live_total = float(tot_s.sum())
        else:
            live_disc = 0.0
            live_total = float(h.get("grand_total", 0.0))

        t1, t2, t3, t4 = st.columns(4)
        h["subtotal"] = t1.number_input("Subtotal", value=float(h.get("subtotal", live_total + live_disc)), step=0.01)
        h["discount_total"] = t2.number_input("Discount Total", value=float(h.get("discount_total", live_disc)), step=0.01)
        h["vat_amount"] = t3.number_input("VAT Amount", value=float(h.get("vat_amount", 0.0)), step=0.01)
        h["grand_total"] = t4.number_input("Grand Total", value=float(h.get("grand_total", live_total)), step=0.01)

        if st.button("Save Receipt to Google Sheets", type="primary"):
            try:
                existing_receipts = cached_load("Receipts")
                if is_duplicate_receipt(existing_receipts, h["date"], h["time"], h["store"], h["grand_total"]):
                    st.warning("Possible duplicate receipt detected (same date, store and total).")
                receipt_id = save_receipt_bundle(SHEET_ID, GCP_SERVICE_ACCOUNT, h, edited_items)
                clear_all_caches()
                st.success(f"Saved as {receipt_id}. Totals and views refreshed.")
                del st.session_state["parsed_header"]
                del st.session_state["parsed_items"]
            except Exception as exc:
                st.error(f"Could not save: {exc}")

# ---------------- TAB 2: ADD MANUALLY ----------------
with tab_add:
    st.subheader("Add an Item or Purchase Manually")
    with st.form("manual_item_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        m_date = c1.date_input("Date", value=date.today()).isoformat()
        m_store = c2.text_input("Store / Shop", placeholder="e.g. Checkers, Superspar")
        m_item = c3.text_input("Item Name", placeholder="e.g. Full Cream Milk 2L")

        c4, c5, c6 = st.columns(3)
        m_brand = c4.text_input("Brand", value="Unknown")
        m_cat = c5.selectbox("Category", CATEGORIES)
        m_pack = c6.text_input("Pack Size / Unit", placeholder="e.g. 2L, 500g")

        c7, c8, c9, c10 = st.columns(4)
        m_qty = c7.number_input("Quantity", min_value=0.01, value=1.0, step=1.0)
        m_unit = c8.number_input("Unit Price", min_value=0.0, value=0.0, step=0.01)
        m_disc = c9.number_input("Discount", min_value=0.0, value=0.0, step=0.01)
        m_total = round(m_qty * m_unit - m_disc, 2)
        c10.metric("Line Total", f"{m_total:.2f}")

        c11, c12, c13 = st.columns(3)
        m_purpose = c11.selectbox("Purpose", PURPOSES)
        m_notes = c12.text_input("Notes", placeholder="Optional note")
        m_sync = c13.checkbox("Also add to Budget Feed", value=True)

        if st.form_submit_button("Save Manual Item", type="primary"):
            if not m_store.strip() or not m_item.strip():
                st.error("Please enter both Store and Item Name.")
            else:
                try:
                    rid = save_single_item(
                        SHEET_ID,
                        GCP_SERVICE_ACCOUNT,
                        {
                            "date": m_date,
                            "store": m_store.strip(),
                            "raw_item_name": m_item.strip(),
                            "standard_name": m_item.strip(),
                            "brand": m_brand.strip() or "Unknown",
                            "item_category": m_cat,
                            "pack_size": m_pack.strip(),
                            "quantity": m_qty,
                            "unit_price": m_unit,
                            "discount": m_disc,
                            "total_price": m_total,
                            "purpose": m_purpose,
                            "notes": m_notes.strip(),
                            "sync_to_budget": m_sync,
                        },
                    )
                    clear_all_caches()
                    st.success(f"Item saved ({rid}) with total {m_total:.2f}.")
                except Exception as exc:
                    st.error(f"Could not save item: {exc}")

# ---------------- TAB 3: DATABASE (LIVE SHEETS VIEW) ----------------
with tab_db:
    st.subheader("Live Google Sheets Database")
    table_choice = st.radio(
        "Select sheet tab",
        ["Receipts", "Line_Items", "Budget_Feed"],
        horizontal=True,
    )
    try:
        raw_df = cached_load(table_choice)
        if raw_df.empty:
            st.info(f"No rows in {table_choice} yet.")
        else:
            filtered = filter_search_sort(raw_df, f"db_{table_choice}")

            # Always-updated live totals
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Rows Shown / Total", f"{len(filtered)} / {len(raw_df)}")

            if table_choice == "Receipts":
                gt = pd.to_numeric(filtered.get("grand_total", 0), errors="coerce").sum()
                ds = pd.to_numeric(filtered.get("discount_total", 0), errors="coerce").sum()
                vt = pd.to_numeric(filtered.get("vat_amount", 0), errors="coerce").sum()
                m2.metric("Grand Total", f"{gt:,.2f}")
                m3.metric("Discounts Total", f"{ds:,.2f}")
                m4.metric("VAT Total", f"{vt:,.2f}")
            elif table_choice == "Line_Items":
                lt = pd.to_numeric(filtered.get("total_price", 0), errors="coerce").sum()
                ld = pd.to_numeric(filtered.get("discount", 0), errors="coerce").sum()
                lq = pd.to_numeric(filtered.get("quantity", 0), errors="coerce").sum()
                m2.metric("Line Items Total", f"{lt:,.2f}")
                m3.metric("Discounts Saved", f"{ld:,.2f}")
                m4.metric("Total Quantity", f"{lq:,.2f}")
            else:
                bt = pd.to_numeric(filtered.get("amount", 0), errors="coerce").sum()
                m2.metric("Budget Feed Total", f"{bt:,.2f}")

            st.dataframe(filtered, use_container_width=True, hide_index=True)
            st.download_button(
                f"Download {table_choice} CSV",
                data=filtered.to_csv(index=False).encode("utf-8"),
                file_name=f"{table_choice}_export.csv",
                mime="text/csv",
            )
    except Exception as exc:
        st.error(f"Could not load {table_choice}: {exc}")

# ---------------- TAB 4: COMPARE & ALERTS ----------------
with tab_compare:
    st.subheader("Price Comparison, Spike Alerts & Discounts")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("No line items saved yet. Scan a receipt or add an item first.")
        else:
            items_df["unit_price"] = pd.to_numeric(items_df["unit_price"], errors="coerce")
            items_df["discount"] = pd.to_numeric(items_df.get("discount", 0), errors="coerce").fillna(0.0)
            items_df["date_dt"] = pd.to_datetime(items_df["date"], errors="coerce")

            # Price-spike & shrinkflation checks
            cutoff = pd.Timestamp.today() - timedelta(days=90)
            recent = items_df[items_df["date_dt"] >= cutoff].copy()
            alerts = []
            for prod, grp in recent.groupby("standard_name"):
                if len(grp) < 2:
                    continue
                avg_p = grp["unit_price"].mean()
                latest_row = grp.sort_values("date_dt").iloc[-1]
                if avg_p > 0 and latest_row["unit_price"] > avg_p * 1.10:
                    pct = ((latest_row["unit_price"] - avg_p) / avg_p) * 100
                    alerts.append(
                        f"**Price Spike:** {prod} at {latest_row['store']} is {latest_row['unit_price']:.2f} (+{pct:.1f}% vs 90-day avg {avg_p:.2f})"
                    )
                if "pack_size" in grp.columns:
                    sizes = [s for s in grp["pack_size"].dropna().astype(str).unique().tolist() if s.strip()]
                    if len(sizes) > 1:
                        alerts.append(f"**Pack Size Change:** {prod} seen in sizes: {', '.join(sizes)}")

            if alerts:
                for a in alerts[:10]:
                    st.warning(a)

            products = sorted(items_df["standard_name"].dropna().astype(str).unique().tolist())
            selected = st.selectbox("Choose a product to compare", products)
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
            st.metric("Lowest Recorded Shop", f"{summary.iloc[0]['store']}", f"{summary.iloc[0]['min_unit_price']:.2f} unit price")
            st.dataframe(summary, use_container_width=True, hide_index=True)

            st.markdown("**Discount Savings by Store**")
            disc_by_store = (
                items_df.groupby("store", as_index=False)["discount"]
                .sum()
                .sort_values("discount", ascending=False)
            )
            st.metric("Total Line-Item Discounts Recorded", f"{disc_by_store['discount'].sum():,.2f}")
            st.dataframe(disc_by_store, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load price comparisons: {exc}")

# ---------------- TAB 5: SHOPPING LIST ----------------
with tab_list:
    st.subheader("Multi-Store Smart Shopping List")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("Scan receipts or add items to build price-optimised shopping lists.")
        else:
            items_df["unit_price"] = pd.to_numeric(items_df["unit_price"], errors="coerce")
            best_by_item = (
                items_df.sort_values("unit_price")
                .groupby("standard_name", as_index=False)
                .first()[["standard_name", "store", "unit_price"]]
            )
            chosen = st.multiselect("Select items for your list", best_by_item["standard_name"].tolist())
            if chosen:
                plan = best_by_item[best_by_item["standard_name"].isin(chosen)].copy()
                plan["qty"] = 1.0
                edited_plan = st.data_editor(plan, num_rows="fixed", use_container_width=True, hide_index=True)
                edited_plan["est_total"] = (
                    pd.to_numeric(edited_plan["unit_price"], errors="coerce").fillna(0.0)
                    * pd.to_numeric(edited_plan["qty"], errors="coerce").fillna(1.0)
                )
                opt_total = float(edited_plan["est_total"].sum())
                st.metric("Estimated Multi-Store Total", f"{opt_total:,.2f}")

                wa_lines = ["*Shopping List (Best Shops)*"]
                for store_name, grp in edited_plan.groupby("store"):
                    wa_lines.append(f"\n*{store_name}*")
                    for _, r in grp.iterrows():
                        wa_lines.append(f"- {r['standard_name']} x{r['qty']:g} (~{r['est_total']:.2f})")
                wa_lines.append(f"\n*Estimated Total:* {opt_total:.2f}")
                wa_text = "\n".join(wa_lines)

                st.text_area("Copyable WhatsApp List", value=wa_text, height=200)
                st.download_button(
                    "Download Shopping List CSV",
                    data=edited_plan.to_csv(index=False).encode("utf-8"),
                    file_name="shopping_list.csv",
                    mime="text/csv",
                )
    except Exception as exc:
        st.error(f"Could not build shopping list: {exc}")

# ---------------- TAB 6: BUDGETS ----------------
with tab_budget:
    st.subheader("Monthly Category Budgets")
    try:
        bf_df = cached_load("Budget_Feed")
        b_df = cached_load("Budgets")

        if b_df.empty:
            st.info("Add monthly limits in the Budgets tab of Receipt_Tracker_DB.")
        else:
            current_month = date.today().strftime("%Y-%m")
            selected_month = st.text_input("Month (YYYY-MM)", value=current_month)
            spent_by_cat = {}
            if not bf_df.empty:
                bf_df["amount"] = pd.to_numeric(bf_df["amount"], errors="coerce").fillna(0.0)
                m_df = bf_df[bf_df["date"].astype(str).str.startswith(selected_month)]
                spent_by_cat = m_df.groupby("category")["amount"].sum().to_dict()

            total_limit = 0.0
            total_spent = 0.0
            for _, row in b_df.iterrows():
                cat = str(row.get("category", ""))
                limit = float(pd.to_numeric(row.get("monthly_limit", 0), errors="coerce") or 0.0)
                spent = float(spent_by_cat.get(cat, 0.0))
                total_limit += limit
                total_spent += spent
                pct = min(spent / limit, 1.0) if limit > 0 else 0.0
                st.markdown(f"**{cat}** — {spent:,.2f} / {limit:,.2f}")
                st.progress(pct)

            c1, c2, c3 = st.columns(3)
            c1.metric("Total Monthly Budget", f"{total_limit:,.2f}")
            c2.metric("Total Spent", f"{total_spent:,.2f}")
            c3.metric("Remaining", f"{total_limit - total_spent:,.2f}")
    except Exception as exc:
        st.error(f"Could not load budgets: {exc}")
