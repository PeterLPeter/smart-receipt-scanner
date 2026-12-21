from datetime import date, timedelta
import pandas as pd
import streamlit as st
from gemini_parser import PurposeTag, ReceiptCategory, parse_receipt_image
from sheets_db import (
    create_custom_list,
    is_duplicate_receipt,
    load_worksheet_df,
    save_receipt_bundle,
    save_single_item,
    update_line_item_list,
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

def get_list_options() -> list[str]:
    try:
        lists_df = cached_load("Lists")
        names = (
            lists_df["list_name"].dropna().astype(str).str.strip().tolist()
            if not lists_df.empty and "list_name" in lists_df.columns
            else []
        )
    except Exception:
        names = []
    base = ["Home Improvement", "Groceries", "Hostel Flat", "Medical & Wellness", "Unassigned"]
    merged = []
    for n in names + base:
        if n and n not in merged:
            merged.append(n)
    return merged

def filter_search_sort(df: pd.DataFrame, key_prefix: str) -> pd.DataFrame:
    if df.empty:
        return df

    c1, c2, c3 = st.columns([2, 1.2, 1])
    search_q = c1.text_input("Search all columns", key=f"{key_prefix}_search", placeholder="Store, item, brand, list, city, phone...")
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
st.caption("Capture receipts, assign items to custom lists (like Home Improvement), track live totals and manage budgets.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

if st.button("Refresh Data from Google Sheets", help="Pulls latest edits made directly in Receipt_Tracker_DB"):
    clear_all_caches()
    st.rerun()

list_options = get_list_options()

tab_scan, tab_add, tab_lists, tab_db, tab_compare, tab_shopping, tab_budget = st.tabs(
    ["Scan", "Add Manually", "Custom Lists & Reports", "Database", "Compare & Alerts", "Shopping List", "Budgets"]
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
                    header_data = parsed.model_dump(exclude={"items"})
                    header_data["image_ref"] = getattr(photo, "name", "")
                    header_data["sync_to_budget"] = True
                    header_data["default_list_name"] = "Home Improvement" if header_data.get("receipt_category") == "Household & Utilities" else "Unassigned"
                    st.session_state["parsed_header"] = header_data

                    rows = []
                    for item in parsed.items:
                        d = item.model_dump()
                        d["list_name"] = header_data["default_list_name"]
                        rows.append(d)
                    st.session_state["parsed_items"] = pd.DataFrame(rows)
                except Exception as exc:
                    st.error(f"Extraction failed: {exc}")

    if "parsed_header" in st.session_state and "parsed_items" in st.session_state:
        st.divider()
        st.subheader("Verify, Assign Lists & Edit Before Saving")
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

            c13, c14, c15, c16 = st.columns(4)
            cat_idx = CATEGORIES.index(h.get("receipt_category")) if h.get("receipt_category") in CATEGORIES else len(CATEGORIES) - 1
            h["receipt_category"] = c13.selectbox("Category", CATEGORIES, index=cat_idx)
            purp_idx = PURPOSES.index(h.get("purpose")) if h.get("purpose") in PURPOSES else 0
            h["purpose"] = c14.selectbox("Purpose", PURPOSES, index=purp_idx)
            def_idx = list_options.index(h.get("default_list_name")) if h.get("default_list_name") in list_options else 0
            h["default_list_name"] = c15.selectbox("Default List for Items", list_options, index=def_idx)
            h["sync_to_budget"] = c16.toggle("Sync to Budget Feed", value=bool(h.get("sync_to_budget", True)))

        edited_items = st.data_editor(
            st.session_state["parsed_items"],
            num_rows="dynamic",
            use_container_width=True,
            key="receipt_items_editor",
            column_config={
                "list_name": st.column_config.SelectboxColumn(
                    "List",
                    options=list_options,
                    required=True,
                )
            },
        )

        # Live totals across all items + per-list breakdown
        if not edited_items.empty:
            qty_s = pd.to_numeric(edited_items.get("quantity", 1.0), errors="coerce").fillna(1.0)
            up_s = pd.to_numeric(edited_items.get("unit_price", 0.0), errors="coerce").fillna(0.0)
            disc_s = pd.to_numeric(edited_items.get("discount", 0.0), errors="coerce").fillna(0.0)
            tot_s = pd.to_numeric(edited_items.get("total_price", qty_s * up_s - disc_s), errors="coerce").fillna(qty_s * up_s - disc_s)
            live_disc = float(disc_s.sum())
            live_total = float(tot_s.sum())

            by_list = (
                edited_items.assign(_tot=tot_s)
                .groupby("list_name", as_index=False)["_tot"]
                .sum()
                .rename(columns={"_tot": "list_total"})
            )
            st.caption("Live Receipt Totals by List: " + " | ".join(f"{r['list_name']}: {r['list_total']:,.2f}" for _, r in by_list.iterrows()))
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
                st.success(f"Saved as {receipt_id}. All list totals and reports are updated.")
                del st.session_state["parsed_header"]
                del st.session_state["parsed_items"]
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save: {exc}")

# ---------------- TAB 2: ADD MANUALLY ----------------
with tab_add:
    st.subheader("Add an Item or Purchase Manually")
    with st.form("manual_item_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        m_date = c1.date_input("Date", value=date.today()).isoformat()
        m_store = c2.text_input("Store / Shop", placeholder="e.g. Builders, Chamberlains, Checkers")
        m_item = c3.text_input("Item Name", placeholder="e.g. Roof Waterproofing 5L")

        c4, c5, c6, c7 = st.columns(4)
        m_brand = c4.text_input("Brand", value="Unknown")
        m_cat = c5.selectbox("Category", CATEGORIES)
        m_pack = c6.text_input("Pack Size / Unit", placeholder="e.g. 5L, 2L")
        m_list = c7.selectbox("Assign to List", list_options, index=list_options.index("Home Improvement") if "Home Improvement" in list_options else 0)

        c8, c9, c10, c11 = st.columns(4)
        m_qty = c8.number_input("Quantity", min_value=0.01, value=1.0, step=1.0)
        m_unit = c9.number_input("Unit Price", min_value=0.0, value=0.0, step=0.01)
        m_disc = c10.number_input("Discount", min_value=0.0, value=0.0, step=0.01)
        m_total = round(m_qty * m_unit - m_disc, 2)
        c11.metric("Line Total", f"{m_total:.2f}")

        c12, c13, c14 = st.columns(3)
        m_purpose = c12.selectbox("Purpose", PURPOSES)
        m_notes = c13.text_input("Notes", placeholder="Optional note")
        m_sync = c14.checkbox("Also add to Budget Feed", value=True)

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
                            "list_name": m_list,
                            "sync_to_budget": m_sync,
                        },
                    )
                    clear_all_caches()
                    st.success(f"Saved {m_item} ({rid}) to '{m_list}' with total {m_total:,.2f}.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not save item: {exc}")

# ---------------- TAB 3: CUSTOM LISTS & REPORTS ----------------
with tab_lists:
    st.subheader("Custom Lists & Spend Reports (Including Home Improvement)")

    with st.expander("Create a New Custom List", expanded=False):
        with st.form("create_list_form", clear_on_submit=True):
            lc1, lc2, lc3 = st.columns([2, 3, 1])
            new_list_name = lc1.text_input("List Name", placeholder="e.g. Garden & Yard")
            new_list_desc = lc2.text_input("Description", placeholder="What belongs in this list?")
            new_list_target = lc3.number_input("Target Budget", min_value=0.0, value=0.0, step=100.0)
            if st.form_submit_button("Create List"):
                if new_list_name.strip():
                    create_custom_list(SHEET_ID, GCP_SERVICE_ACCOUNT, new_list_name, new_list_desc, new_list_target)
                    clear_all_caches()
                    st.success(f"Created list '{new_list_name.strip()}'.")
                    st.rerun()

    try:
        items_df = cached_load("Line_Items")
        lists_df = cached_load("Lists")

        if items_df.empty:
            st.info("No line items saved yet. Scan a receipt or add an item first.")
        else:
            items_df = items_df.copy()
            items_df["sheet_row"] = items_df.index + 2
            items_df["total_price_num"] = pd.to_numeric(items_df.get("total_price", 0), errors="coerce").fillna(0.0)
            if "list_name" not in items_df.columns:
                items_df["list_name"] = "Unassigned"
            items_df["list_name"] = items_df["list_name"].replace("", "Unassigned").fillna("Unassigned")

            # Live totals across ALL lists
            roll = (
                items_df.groupby("list_name", as_index=False)
                .agg(items_count=("total_price_num", "count"), total_spent=("total_price_num", "sum"))
                .sort_values("total_spent", ascending=False)
            )
            if not lists_df.empty and "list_name" in lists_df.columns:
                lists_df["target_budget_num"] = pd.to_numeric(lists_df.get("target_budget", 0), errors="coerce").fillna(0.0)
                roll = roll.merge(lists_df[["list_name", "target_budget_num"]], on="list_name", how="left")
                roll["target_budget_num"] = roll["target_budget_num"].fillna(0.0)
                roll["remaining"] = roll["target_budget_num"] - roll["total_spent"]

            st.markdown("### All Lists — Live Totals")
            st.metric("Grand Total Across All Lists", f"{items_df['total_price_num'].sum():,.2f}")
            st.dataframe(roll, use_container_width=True, hide_index=True)

            # Dedicated Home Improvement / Selected List Report
            st.divider()
            report_list = st.selectbox(
                "Select a list for detailed report",
                list_options,
                index=list_options.index("Home Improvement") if "Home Improvement" in list_options else 0,
            )
            sub = items_df[items_df["list_name"] == report_list].copy()
            sub_total = float(sub["total_price_num"].sum())
            target_val = 0.0
            if not lists_df.empty and "list_name" in lists_df.columns:
                m = lists_df[lists_df["list_name"] == report_list]
                if not m.empty:
                    target_val = float(pd.to_numeric(m.iloc[0].get("target_budget", 0), errors="coerce") or 0.0)

            r1, r2, r3 = st.columns(3)
            r1.metric(f"{report_list} Total Spent", f"{sub_total:,.2f}")
            r2.metric("Items in List", f"{len(sub)}")
            r3.metric("Target Budget / Remaining", f"{target_val:,.2f} / {target_val - sub_total:,.2f}")

            if target_val > 0:
                st.progress(min(sub_total / target_val, 1.0))

            if not sub.empty:
                st.markdown("**Breakdown by Store**")
                st.dataframe(
                    sub.groupby("store", as_index=False)["total_price_num"]
                    .sum()
                    .rename(columns={"total_price_num": "spent"})
                    .sort_values("spent", ascending=False),
                    use_container_width=True,
                    hide_index=True,
                )
                st.markdown("**Breakdown by Category**")
                st.dataframe(
                    sub.groupby("item_category", as_index=False)["total_price_num"]
                    .sum()
                    .rename(columns={"total_price_num": "spent"})
                    .sort_values("spent", ascending=False),
                    use_container_width=True,
                    hide_index=True,
                )
                st.markdown("**Items in This List**")
                st.dataframe(
                    sub[["date", "store", "standard_name", "brand", "item_category", "quantity", "unit_price", "discount", "total_price"]],
                    use_container_width=True,
                    hide_index=True,
                )
                st.download_button(
                    f"Download {report_list} Report CSV",
                    data=sub.drop(columns=["sheet_row", "total_price_num"]).to_csv(index=False).encode("utf-8"),
                    file_name=f"{report_list.lower().replace(' ', '_')}_report.csv",
                    mime="text/csv",
                )

            # Quick reassignment dropdown for any existing line item
            st.divider()
            st.markdown("### Move Any Existing Item to Another List")
            item_labels = [
                f"Row {int(r['sheet_row'])}: {r.get('date', '')} | {r.get('store', '')} | {r.get('standard_name', '')} ({r['total_price_num']:,.2f}) [Now: {r['list_name']}]"
                for _, r in items_df.iterrows()
            ]
            chosen_label = st.selectbox("Choose item", item_labels)
            chosen_idx = item_labels.index(chosen_label)
            chosen_row = items_df.iloc[chosen_idx]
            new_assigned_list = st.selectbox("Move to list", list_options, key="reassign_list_select")
            if st.button("Update Item List & Recalculate Totals"):
                update_line_item_list(SHEET_ID, GCP_SERVICE_ACCOUNT, int(chosen_row["sheet_row"]), new_assigned_list)
                clear_all_caches()
                st.success(f"Moved item to '{new_assigned_list}' and recalculated all totals.")
                st.rerun()
    except Exception as exc:
        st.error(f"Could not load lists report: {exc}")

# ---------------- TAB 4: DATABASE ----------------
with tab_db:
    st.subheader("Live Google Sheets Database")
    table_choice = st.radio("Select sheet tab", ["Receipts", "Line_Items", "Budget_Feed", "Lists"], horizontal=True)
    try:
        raw_df = cached_load(table_choice)
        if raw_df.empty:
            st.info(f"No rows in {table_choice} yet.")
        else:
            filtered = filter_search_sort(raw_df, f"db_{table_choice}")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Rows Shown / Total", f"{len(filtered)} / {len(raw_df)}")

            if table_choice == "Receipts":
                m2.metric("Grand Total", f"{pd.to_numeric(filtered.get('grand_total', 0), errors='coerce').sum():,.2f}")
                m3.metric("Discounts Total", f"{pd.to_numeric(filtered.get('discount_total', 0), errors='coerce').sum():,.2f}")
                m4.metric("VAT Total", f"{pd.to_numeric(filtered.get('vat_amount', 0), errors='coerce').sum():,.2f}")
            elif table_choice == "Line_Items":
                m2.metric("Line Items Total", f"{pd.to_numeric(filtered.get('total_price', 0), errors='coerce').sum():,.2f}")
                m3.metric("Discounts Saved", f"{pd.to_numeric(filtered.get('discount', 0), errors='coerce').sum():,.2f}")
                m4.metric("Total Quantity", f"{pd.to_numeric(filtered.get('quantity', 0), errors='coerce').sum():,.2f}")
            elif table_choice == "Budget_Feed":
                m2.metric("Budget Feed Total", f"{pd.to_numeric(filtered.get('amount', 0), errors='coerce').sum():,.2f}")
            else:
                m2.metric("Target Budgets Total", f"{pd.to_numeric(filtered.get('target_budget', 0), errors='coerce').sum():,.2f}")

            st.dataframe(filtered, use_container_width=True, hide_index=True)
            st.download_button(
                f"Download {table_choice} CSV",
                data=filtered.to_csv(index=False).encode("utf-8"),
                file_name=f"{table_choice}_export.csv",
                mime="text/csv",
            )
    except Exception as exc:
        st.error(f"Could not load {table_choice}: {exc}")

# ---------------- TAB 5: COMPARE & ALERTS ----------------
with tab_compare:
    st.subheader("Price Comparison, Spike Alerts & Discounts")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("No line items saved yet.")
        else:
            items_df["unit_price"] = pd.to_numeric(items_df["unit_price"], errors="coerce")
            items_df["discount"] = pd.to_numeric(items_df.get("discount", 0), errors="coerce").fillna(0.0)
            items_df["date_dt"] = pd.to_datetime(items_df["date"], errors="coerce")

            cutoff = pd.Timestamp.today() - timedelta(days=90)
            recent = items_df[items_df["date_dt"] >= cutoff].copy()
            for prod, grp in recent.groupby("standard_name"):
                if len(grp) < 2:
                    continue
                avg_p = grp["unit_price"].mean()
                latest_row = grp.sort_values("date_dt").iloc[-1]
                if avg_p > 0 and latest_row["unit_price"] > avg_p * 1.10:
                    pct = ((latest_row["unit_price"] - avg_p) / avg_p) * 100
                    st.warning(f"**Price Spike:** {prod} at {latest_row['store']} is {latest_row['unit_price']:.2f} (+{pct:.1f}% vs 90-day avg {avg_p:.2f})")

            products = sorted(items_df["standard_name"].dropna().astype(str).unique().tolist())
            selected = st.selectbox("Choose a product to compare", products)
            sub = items_df[items_df["standard_name"] == selected].copy()
            summary = (
                sub.groupby("store", as_index=False)
                .agg(avg_unit_price=("unit_price", "mean"), min_unit_price=("unit_price", "min"), purchases=("unit_price", "count"))
                .sort_values("min_unit_price")
            )
            st.metric("Lowest Recorded Shop", f"{summary.iloc[0]['store']}", f"{summary.iloc[0]['min_unit_price']:.2f} unit price")
            st.dataframe(summary, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load comparisons: {exc}")

# ---------------- TAB 6: SHOPPING LIST ----------------
with tab_shopping:
    st.subheader("Multi-Store Smart Shopping List")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("Scan receipts or add items first.")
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
                st.text_area("Copyable WhatsApp List", value="\n".join(wa_lines), height=200)
    except Exception as exc:
        st.error(f"Could not build shopping list: {exc}")

# ---------------- TAB 7: BUDGETS ----------------
with tab_budget:
    st.subheader("Monthly Category Budgets")
    try:
        bf_df = cached_load("Budget_Feed")
        b_df = cached_load("Budgets")
        if b_df.empty:
            st.info("Add monthly limits in the Budgets tab of Receipt_Tracker_DB.")
        else:
            selected_month = st.text_input("Month (YYYY-MM)", value=date.today().strftime("%Y-%m"))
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
                st.markdown(f"**{cat}** — {spent:,.2f} / {limit:,.2f}")
                st.progress(min(spent / limit, 1.0) if limit > 0 else 0.0)

            c1, c2, c3 = st.columns(3)
            c1.metric("Total Monthly Budget", f"{total_limit:,.2f}")
            c2.metric("Total Spent", f"{total_spent:,.2f}")
            c3.metric("Remaining", f"{total_limit - total_spent:,.2f}")
    except Exception as exc:
        st.error(f"Could not load budgets: {exc}")
