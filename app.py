from datetime import date, timedelta
import pandas as pd
import streamlit as st
from gemini_parser import PurposeTag, ReceiptCategory, parse_receipt_image
from sheets_db import (
    create_custom_list,
    delete_receipt_everywhere,
    find_duplicate_receipts,
    is_duplicate_receipt,
    load_worksheet_df,
    reassign_budget_feed_category,
    save_receipt_bundle,
    save_single_item,
    update_line_item_list,
    upsert_budget_limit,
)

st.set_page_config(page_title="Smart Receipt Scanner", page_icon="🧾", layout="wide")

st.markdown(
    """
    <style>
    .stButton > button { width: 100%; border-radius: 10px; padding: 0.65rem 1rem; font-weight: 600; }
    [data-testid="stMetricValue"] { font-size: 1.25rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

def fmt_n(val: float) -> str:
    try:
        return f"N$ {float(val):,.2f}"
    except Exception:
        return "N$ 0.00"

def clean_num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(
        series.astype(str).str.replace("N$", "", regex=False).str.replace(",", "", regex=False).str.strip(),
        errors="coerce",
    ).fillna(0.0)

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
    out = []
    for n in names + base:
        if n and n not in out:
            out.append(n)
    return out

def get_budget_categories() -> list[str]:
    try:
        b_df = cached_load("Budgets")
        names = (
            b_df["category"].dropna().astype(str).str.strip().tolist()
            if not b_df.empty and "category" in b_df.columns
            else []
        )
    except Exception:
        names = []
    out = []
    for n in names + CATEGORIES:
        if n and n not in out:
            out.append(n)
    return out

def filter_search_sort(df: pd.DataFrame, key_prefix: str) -> pd.DataFrame:
    if df.empty:
        return df
    c1, c2, c3 = st.columns([2, 1.2, 1])
    search_q = c1.text_input("Search all columns", key=f"{key_prefix}_search", placeholder="Store, item, brand, list, city...")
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
st.caption("All amounts formatted in Namibian Dollars (N$). Live totals, duplicate controls, item catalogue & weekly/monthly/yearly budgets.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

if st.button("Refresh Data from Google Sheets"):
    clear_all_caches()
    st.rerun()

list_options = get_list_options()
budget_cats = get_budget_categories()

tab_scan, tab_add, tab_items, tab_lists, tab_db, tab_compare, tab_shopping, tab_budget = st.tabs(
    ["Scan", "Add Manually", "Items Database", "Custom Lists", "Database & Delete", "Compare & Alerts", "Shopping List", "Budgets & Time"]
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
                    st.session_state["parsed_items"] = pd.DataFrame(
                        [{**i.model_dump(), "list_name": header_data["default_list_name"]} for i in parsed.items]
                    )
                    st.session_state["pending_dup_confirm"] = False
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

            c10, c11, c12, c13 = st.columns(4)
            cat_idx = budget_cats.index(h.get("receipt_category")) if h.get("receipt_category") in budget_cats else 0
            h["receipt_category"] = c10.selectbox("Budget Category", budget_cats, index=cat_idx)
            purp_idx = PURPOSES.index(h.get("purpose")) if h.get("purpose") in PURPOSES else 0
            h["purpose"] = c11.selectbox("Purpose", PURPOSES, index=purp_idx)
            def_idx = list_options.index(h.get("default_list_name")) if h.get("default_list_name") in list_options else 0
            h["default_list_name"] = c12.selectbox("Default List", list_options, index=def_idx)
            h["sync_to_budget"] = c13.toggle("Sync to Budget Feed", value=bool(h.get("sync_to_budget", True)))

        edited_items = st.data_editor(
            st.session_state["parsed_items"],
            num_rows="dynamic",
            use_container_width=True,
            key="receipt_items_editor",
            column_config={"list_name": st.column_config.SelectboxColumn("List", options=list_options, required=True)},
        )

        if not edited_items.empty:
            qty_s = clean_num(edited_items.get("quantity", pd.Series([1.0] * len(edited_items))))
            up_s = clean_num(edited_items.get("unit_price", pd.Series([0.0] * len(edited_items))))
            disc_s = clean_num(edited_items.get("discount", pd.Series([0.0] * len(edited_items))))
            tot_s = clean_num(edited_items.get("total_price", qty_s * up_s - disc_s))
            live_disc = float(disc_s.sum())
            live_total = float(tot_s.sum())
        else:
            live_disc, live_total = 0.0, float(h.get("grand_total", 0.0))

        t1, t2, t3, t4 = st.columns(4)
        h["subtotal"] = t1.number_input("Subtotal (N$)", value=float(h.get("subtotal", live_total + live_disc)), step=0.01)
        h["discount_total"] = t2.number_input("Discount Total (N$)", value=float(h.get("discount_total", live_disc)), step=0.01)
        h["vat_amount"] = t3.number_input("VAT Amount (N$)", value=float(h.get("vat_amount", 0.0)), step=0.01)
        h["grand_total"] = t4.number_input("Grand Total (N$)", value=float(h.get("grand_total", live_total)), step=0.01)

        if st.session_state.get("pending_dup_confirm"):
            st.warning(
                f"Duplicate detected: {h['store']} on {h['date']} for {fmt_n(h['grand_total'])}. "
                "Do you want to accept and save it anyway, or reject it?"
            )
            dc1, dc2 = st.columns(2)
            if dc1.button("Accept & Save Anyway", type="primary"):
                rid = save_receipt_bundle(SHEET_ID, GCP_SERVICE_ACCOUNT, h, edited_items)
                clear_all_caches()
                st.success(f"Saved duplicate receipt as {rid}.")
                for k in ["parsed_header", "parsed_items", "pending_dup_confirm"]:
                    st.session_state.pop(k, None)
                st.rerun()
            if dc2.button("Reject & Discard"):
                for k in ["parsed_header", "parsed_items", "pending_dup_confirm"]:
                    st.session_state.pop(k, None)
                st.info("Duplicate receipt discarded.")
                st.rerun()
        else:
            if st.button("Save Receipt to Google Sheets", type="primary"):
                existing_receipts = cached_load("Receipts")
                if is_duplicate_receipt(existing_receipts, h["date"], h["time"], h["store"], h["grand_total"]):
                    st.session_state["pending_dup_confirm"] = True
                    st.rerun()
                else:
                    rid = save_receipt_bundle(SHEET_ID, GCP_SERVICE_ACCOUNT, h, edited_items)
                    clear_all_caches()
                    st.success(f"Saved as {rid} ({fmt_n(h['grand_total'])}).")
                    st.session_state.pop("parsed_header", None)
                    st.session_state.pop("parsed_items", None)
                    st.rerun()

# ---------------- TAB 2: ADD MANUALLY ----------------
with tab_add:
    st.subheader("Add an Item or Purchase Manually")
    with st.form("manual_item_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        m_date = c1.date_input("Date", value=date.today()).isoformat()
        m_store = c2.text_input("Store / Shop", placeholder="e.g. Checkers, Superspar, WB Hardware")
        m_item = c3.text_input("Item Name", placeholder="e.g. Brown Bread 700g")

        c4, c5, c6, c7 = st.columns(4)
        m_brand = c4.text_input("Brand", value="Unknown")
        m_cat = c5.selectbox("Budget Category", budget_cats)
        m_pack = c6.text_input("Pack Size / Unit", placeholder="e.g. 2L, 700g")
        m_list = c7.selectbox("Assign to List", list_options)

        c8, c9, c10, c11 = st.columns(4)
        m_qty = c8.number_input("Quantity", min_value=0.01, value=1.0, step=1.0)
        m_unit = c9.number_input("Unit Price (N$)", min_value=0.0, value=0.0, step=0.01)
        m_disc = c10.number_input("Discount (N$)", min_value=0.0, value=0.0, step=0.01)
        m_total = round(m_qty * m_unit - m_disc, 2)
        c11.metric("Line Total", fmt_n(m_total))

        c12, c13, c14 = st.columns(3)
        m_purpose = c12.selectbox("Purpose", PURPOSES)
        m_notes = c13.text_input("Notes")
        m_sync = c14.checkbox("Also add to Budget Feed", value=True)

        if st.form_submit_button("Save Manual Item", type="primary"):
            if m_store.strip() and m_item.strip():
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
                st.success(f"Saved {m_item} ({rid}) — {fmt_n(m_total)}.")
                st.rerun()

# ---------------- TAB 3: ITEMS DATABASE ----------------
with tab_items:
    st.subheader("Items Database — Frequency, Quantities & Total Spent")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("No line items saved yet.")
        else:
            df = items_df.copy()
            df["qty_num"] = clean_num(df.get("quantity", pd.Series([0] * len(df))))
            df["unit_num"] = clean_num(df.get("unit_price", pd.Series([0] * len(df))))
            df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
            df["name"] = df.get("standard_name", df.get("raw_item_name", "Unknown")).astype(str).str.strip()

            agg = (
                df.groupby("name", as_index=False)
                .agg(
                    times_purchased=("name", "count"),
                    total_qty=("qty_num", "sum"),
                    total_spent_num=("tot_num", "sum"),
                    avg_unit_num=("unit_num", "mean"),
                    min_unit_num=("unit_num", "min"),
                )
                .sort_values("total_spent_num", ascending=False)
            )
            agg["total_spent"] = agg["total_spent_num"].map(fmt_n)
            agg["avg_unit_price"] = agg["avg_unit_num"].map(fmt_n)
            agg["min_unit_price"] = agg["min_unit_num"].map(fmt_n)

            m1, m2, m3 = st.columns(3)
            m1.metric("Unique Items", f"{len(agg)}")
            m2.metric("Total Quantities Bought", f"{agg['total_qty'].sum():,.2f}")
            m3.metric("Total Spent Across All Items", fmt_n(agg["total_spent_num"].sum()))

            shown = filter_search_sort(
                agg[["name", "times_purchased", "total_qty", "total_spent", "avg_unit_price", "min_unit_price"]],
                "items_catalogue",
            )
            st.dataframe(shown, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not build Items Database: {exc}")

# ---------------- TAB 4: CUSTOM LISTS ----------------
with tab_lists:
    st.subheader("Custom Lists & Spend Reports (e.g. Home Improvement)")
    with st.expander("Create a New Custom List"):
        with st.form("create_list_form", clear_on_submit=True):
            lc1, lc2, lc3 = st.columns([2, 3, 1])
            nl_name = lc1.text_input("List Name")
            nl_desc = lc2.text_input("Description")
            nl_tgt = lc3.number_input("Target Budget (N$)", min_value=0.0, value=0.0, step=100.0)
            if st.form_submit_button("Create List") and nl_name.strip():
                create_custom_list(SHEET_ID, GCP_SERVICE_ACCOUNT, nl_name, nl_desc, nl_tgt)
                clear_all_caches()
                st.success(f"Created list '{nl_name.strip()}'.")
                st.rerun()
    try:
        items_df = cached_load("Line_Items")
        lists_df = cached_load("Lists")
        if items_df.empty:
            st.info("No line items saved yet.")
        else:
            df = items_df.copy()
            df["sheet_row"] = df.index + 2
            df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
            df["list_name"] = df.get("list_name", "Unassigned").replace("", "Unassigned").fillna("Unassigned")

            roll = (
                df.groupby("list_name", as_index=False)
                .agg(items_count=("tot_num", "count"), spent_num=("tot_num", "sum"))
                .sort_values("spent_num", ascending=False)
            )
            roll["total_spent"] = roll["spent_num"].map(fmt_n)
            st.metric("Grand Total Across All Lists", fmt_n(df["tot_num"].sum()))
            st.dataframe(roll[["list_name", "items_count", "total_spent"]], use_container_width=True, hide_index=True)

            rep = st.selectbox(
                "Detailed report for list",
                list_options,
                index=list_options.index("Home Improvement") if "Home Improvement" in list_options else 0,
            )
            sub = df[df["list_name"] == rep].copy()
            sub_total = float(sub["tot_num"].sum())
            target_val = 0.0
            if not lists_df.empty and "list_name" in lists_df.columns:
                match = lists_df[lists_df["list_name"] == rep]
                if not match.empty:
                    target_val = float(clean_num(match["target_budget"]).iloc[0])
            r1, r2, r3 = st.columns(3)
            r1.metric(f"{rep} Total Spent", fmt_n(sub_total))
            r2.metric("Items", f"{len(sub)}")
            r3.metric("Target / Remaining", f"{fmt_n(target_val)} / {fmt_n(target_val - sub_total)}")
            if target_val > 0:
                st.progress(min(sub_total / target_val, 1.0))

            item_labels = [
                f"Row {int(r['sheet_row'])}: {r.get('date', '')} | {r.get('store', '')} | {r.get('standard_name', '')} ({fmt_n(r['tot_num'])}) [{r['list_name']}]"
                for _, r in df.iterrows()
            ]
            chosen_lbl = st.selectbox("Move item to another list", item_labels)
            new_list = st.selectbox("Target list", list_options, key="move_list_sel")
            if st.button("Move Item & Recalculate"):
                row_num = int(df.iloc[item_labels.index(chosen_lbl)]["sheet_row"])
                update_line_item_list(SHEET_ID, GCP_SERVICE_ACCOUNT, row_num, new_list)
                clear_all_caches()
                st.success(f"Moved item to '{new_list}'.")
                st.rerun()
    except Exception as exc:
        st.error(f"Could not load lists: {exc}")

# ---------------- TAB 5: DATABASE & DELETE ----------------
with tab_db:
    st.subheader("Live Google Sheets Database & Duplicate Removal")
    table_choice = st.radio("Select sheet tab", ["Receipts", "Line_Items", "Budget_Feed", "Lists", "Budgets"], horizontal=True)
    try:
        raw_df = cached_load(table_choice)
        if raw_df.empty:
            st.info(f"No rows in {table_choice}.")
        else:
            filtered = filter_search_sort(raw_df, f"db_{table_choice}")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Rows Shown / Total", f"{len(filtered)} / {len(raw_df)}")

            if table_choice == "Receipts":
                m2.metric("Subtotal", fmt_n(clean_num(filtered.get("subtotal", pd.Series([0]))).sum()))
                m3.metric("VAT Total", fmt_n(clean_num(filtered.get("vat_amount", pd.Series([0]))).sum()))
                m4.metric("Grand Total", fmt_n(clean_num(filtered.get("grand_total", pd.Series([0]))).sum()))
            elif table_choice == "Line_Items":
                m2.metric("Items Total", fmt_n(clean_num(filtered.get("total_price", pd.Series([0]))).sum()))
                m3.metric("Discounts", fmt_n(clean_num(filtered.get("discount", pd.Series([0]))).sum()))
                m4.metric("Quantity", f"{clean_num(filtered.get('quantity', pd.Series([0]))).sum():,.2f}")
            elif table_choice == "Budget_Feed":
                m2.metric("Budget Feed Total", fmt_n(clean_num(filtered.get("amount", pd.Series([0]))).sum()))
            elif table_choice == "Budgets":
                m2.metric("Monthly Limits Total", fmt_n(clean_num(filtered.get("monthly_limit", pd.Series([0]))).sum()))
            else:
                m2.metric("List Targets Total", fmt_n(clean_num(filtered.get("target_budget", pd.Series([0]))).sum()))

            st.dataframe(filtered, use_container_width=True, hide_index=True)

            if table_choice == "Receipts":
                st.divider()
                st.markdown("### Duplicate Detector & Cross-Tab Delete")
                dups = find_duplicate_receipts(raw_df)
                if not dups.empty:
                    st.warning(f"Found {len(dups)} potential duplicate receipt rows:")
                    st.dataframe(dups[["receipt_id", "date", "time", "store", "subtotal", "grand_total"]], use_container_width=True, hide_index=True)

                del_labels = [
                    f"{r.get('receipt_id', '')} | {r.get('date', '')} | {r.get('store', '')} | {fmt_n(clean_num(pd.Series([r.get('grand_total', 0)])).iloc[0])}"
                    for _, r in raw_df.iterrows()
                ]
                chosen_del = st.selectbox("Select receipt to remove everywhere (Receipts, Line_Items & Budget_Feed)", del_labels)
                if st.button("Delete Selected Receipt Across All Tabs"):
                    rec = raw_df.iloc[del_labels.index(chosen_del)]
                    res = delete_receipt_everywhere(
                        SHEET_ID,
                        GCP_SERVICE_ACCOUNT,
                        receipt_id=str(rec.get("receipt_id", "")),
                        store=str(rec.get("store", "")),
                        date_str=str(rec.get("date", "")),
                        grand_total=float(clean_num(pd.Series([rec.get("grand_total", 0)])).iloc[0]),
                    )
                    clear_all_caches()
                    st.success(f"Deleted: {res}")
                    st.rerun()
    except Exception as exc:
        st.error(f"Could not load {table_choice}: {exc}")

# ---------------- TAB 6: COMPARE & ALERTS ----------------
with tab_compare:
    st.subheader("Price Comparison & Spike Alerts")
    try:
        items_df = cached_load("Line_Items")
        if not items_df.empty:
            items_df["unit_num"] = clean_num(items_df["unit_price"])
            products = sorted(items_df["standard_name"].dropna().astype(str).unique().tolist())
            selected = st.selectbox("Choose a product", products)
            sub = items_df[items_df["standard_name"] == selected].copy()
            summary = (
                sub.groupby("store", as_index=False)
                .agg(avg_num=("unit_num", "mean"), min_num=("unit_num", "min"), purchases=("unit_num", "count"))
                .sort_values("min_num")
            )
            summary["avg_unit_price"] = summary["avg_num"].map(fmt_n)
            summary["min_unit_price"] = summary["min_num"].map(fmt_n)
            st.metric("Lowest Recorded Shop", f"{summary.iloc[0]['store']}", fmt_n(summary.iloc[0]["min_num"]))
            st.dataframe(summary[["store", "avg_unit_price", "min_unit_price", "purchases"]], use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load comparisons: {exc}")

# ---------------- TAB 7: SHOPPING LIST ----------------
with tab_shopping:
    st.subheader("Multi-Store Smart Shopping List")
    try:
        items_df = cached_load("Line_Items")
        if not items_df.empty:
            items_df["unit_num"] = clean_num(items_df["unit_price"])
            best = items_df.sort_values("unit_num").groupby("standard_name", as_index=False).first()[["standard_name", "store", "unit_num"]]
            chosen = st.multiselect("Select items", best["standard_name"].tolist())
            if chosen:
                plan = best[best["standard_name"].isin(chosen)].copy()
                plan["qty"] = 1.0
                edited = st.data_editor(plan, num_rows="fixed", use_container_width=True, hide_index=True)
                edited["est_num"] = clean_num(edited["unit_num"]) * clean_num(edited["qty"])
                st.metric("Estimated Multi-Store Total", fmt_n(edited["est_num"].sum()))
    except Exception as exc:
        st.error(f"Could not build list: {exc}")

# ---------------- TAB 8: BUDGETS & TIME BREAKDOWNS ----------------
with tab_budget:
    st.subheader("Budgets & Time Breakdowns (Year / Month / Week / Day)")
    try:
        bf_df = cached_load("Budget_Feed")
        b_df = cached_load("Budgets")

        with st.expander("Set / Update a Budget Target"):
            with st.form("upsert_budget_form", clear_on_submit=True):
                bc1, bc2, bc3 = st.columns(3)
                b_cat = bc1.text_input("Category Name", placeholder="e.g. Groceries or Garden")
                b_lim = bc2.number_input("Monthly Target (N$)", min_value=0.0, value=0.0, step=100.0)
                b_note = bc3.text_input("Notes")
                if st.form_submit_button("Save Budget Target") and b_cat.strip():
                    upsert_budget_limit(SHEET_ID, GCP_SERVICE_ACCOUNT, b_cat.strip(), b_lim, "NAD", b_note)
                    clear_all_caches()
                    st.success(f"Updated budget for '{b_cat.strip()}' to {fmt_n(b_lim)}/month.")
                    st.rerun()

        if not bf_df.empty:
            bf = bf_df.copy()
            bf["sheet_row"] = bf.index + 2
            bf["amt_num"] = clean_num(bf["amount"])
            bf["dt"] = pd.to_datetime(bf["date"], errors="coerce")
            bf["year"] = bf["dt"].dt.year.astype("Int64").astype(str)
            bf["month"] = bf["dt"].dt.to_period("M").astype(str)
            bf["week"] = bf["dt"].dt.strftime("%Y-W%V")
            bf["day"] = bf["dt"].dt.strftime("%Y-%m-%d")

            st.markdown("### Time Period Totals")
            t_period = st.radio("Group spending by", ["Year", "Month", "Week", "Day"], horizontal=True)
            p_col = t_period.lower()
            p_sum = bf.groupby(p_col, as_index=False)["amt_num"].sum().sort_values(p_col, ascending=False)
            p_sum["total_spent"] = p_sum["amt_num"].map(fmt_n)
            st.metric(f"All-Time Total ({len(bf)} entries)", fmt_n(bf["amt_num"].sum()))
            st.dataframe(p_sum[[p_col, "total_spent"]], use_container_width=True, hide_index=True)

            st.divider()
            st.markdown("### Real-Time Budget vs Actual (Weekly / Monthly / Yearly)")
            window = st.selectbox("View period", ["Month", "Week", "Year"])
            if window == "Month":
                sel_val = st.selectbox("Select Month", sorted(bf["month"].dropna().unique().tolist(), reverse=True))
                w_df = bf[bf["month"] == sel_val]
                factor = 1.0
            elif window == "Week":
                sel_val = st.selectbox("Select Week", sorted(bf["week"].dropna().unique().tolist(), reverse=True))
                w_df = bf[bf["week"] == sel_val]
                factor = 1.0 / 4.33
            else:
                sel_val = st.selectbox("Select Year", sorted(bf["year"].dropna().unique().tolist(), reverse=True))
                w_df = bf[bf["year"] == sel_val]
                factor = 12.0

            spent_map = w_df.groupby("category")["amt_num"].sum().to_dict()
            all_cats = sorted(set(budget_cats) | set(spent_map.keys()))
            rows_out = []
            tot_tgt, tot_act = 0.0, 0.0
            for cat in all_cats:
                m_lim = 0.0
                if not b_df.empty and "category" in b_df.columns:
                    match = b_df[b_df["category"].astype(str).str.strip().str.lower() == cat.lower()]
                    if not match.empty:
                        m_lim = float(clean_num(match["monthly_limit"]).iloc[0])
                tgt = round(m_lim * factor, 2)
                act = float(spent_map.get(cat, 0.0))
                var = tgt - act
                tot_tgt += tgt
                tot_act += act
                status = "Overspent" if (tgt > 0 and act > tgt) else "Under / On Target"
                rows_out.append(
                    {
                        "category": cat,
                        "target": fmt_n(tgt),
                        "actual": fmt_n(act),
                        "variance": fmt_n(var),
                        "status": status,
                    }
                )
            b1, b2, b3 = st.columns(3)
            b1.metric(f"{window} Target Total", fmt_n(tot_tgt))
            b2.metric(f"{window} Actual Total", fmt_n(tot_act))
            b3.metric("Remaining / Variance", fmt_n(tot_tgt - tot_act))
            st.dataframe(pd.DataFrame(rows_out), use_container_width=True, hide_index=True)

            st.divider()
            st.markdown("### Move an Expense Between Budgets")
            bf_labels = [
                f"Row {int(r['sheet_row'])}: {r.get('date', '')} | {r.get('description', '')} | {fmt_n(r['amt_num'])} [Now: {r.get('category', '')}]"
                for _, r in bf.iterrows()
            ]
            chosen_bf = st.selectbox("Select Budget_Feed entry", bf_labels)
            new_bcat = st.selectbox("Move to budget category", all_cats, key="move_bcat_sel")
            if st.button("Move Expense to Selected Budget"):
                rn = int(bf.iloc[bf_labels.index(chosen_bf)]["sheet_row"])
                reassign_budget_feed_category(SHEET_ID, GCP_SERVICE_ACCOUNT, rn, new_bcat)
                clear_all_caches()
                st.success(f"Moved expense to '{new_bcat}'.")
                st.rerun()
        else:
            st.info("No entries in Budget_Feed yet.")
    except Exception as exc:
        st.error(f"Could not load budgets: {exc}")
