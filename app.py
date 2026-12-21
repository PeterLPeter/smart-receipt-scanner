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
    .stButton > button { width: 100%; border-radius: 10px; padding: 0.6rem 1rem; font-weight: 600; }
    [data-testid="stMetric"] {
        background: rgba(128, 128, 128, 0.08);
        border: 1px solid rgba(128, 128, 128, 0.18);
        border-radius: 12px;
        padding: 12px 16px;
    }
    [data-testid="stMetricValue"] { font-size: 1.25rem; font-weight: 700; }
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
        series.astype(str)
        .str.replace("N$", "", regex=False)
        .str.replace(",", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip(),
        errors="coerce",
    ).fillna(0.0)


def append_totals_row(df: pd.DataFrame, sum_cols: list[str], label_col: str | None = None, currency_cols: list[str] | None = None) -> pd.DataFrame:
    if df.empty:
        return df
    currency_cols = currency_cols or []
    out = df.copy()
    total_row = {c: "" for c in out.columns}
    lbl = label_col or out.columns[0]
    total_row[lbl] = "TOTAL"
    for c in sum_cols:
        if c in out.columns:
            val = float(clean_num(out[c]).sum())
            total_row[c] = fmt_n(val) if c in currency_cols else round(val, 2)
    return pd.concat([out, pd.DataFrame([total_row])], ignore_index=True)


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


def filter_search_sort(df: pd.DataFrame, key_prefix: str, default_sort: str | None = None) -> pd.DataFrame:
    if df.empty:
        return df
    cols = list(df.columns)
    def_col = default_sort if default_sort in cols else ("date" if "date" in cols else cols[0])
    def_idx = cols.index(def_col)

    c1, c2, c3 = st.columns([2, 1.2, 1])
    search_q = c1.text_input("Search all columns", key=f"{key_prefix}_search", placeholder="Store, item, brand, list, city...")
    sort_col = c2.selectbox("Sort by column", cols, index=def_idx, key=f"{key_prefix}_sort_col")
    sort_asc = c3.selectbox("Order", ["Descending", "Ascending"] if def_col == "date" else ["Ascending", "Descending"], key=f"{key_prefix}_sort_ord") == "Ascending"

    out = df.copy()
    with st.expander("Filter columns", expanded=False):
        filter_cols = st.multiselect("Choose columns to filter", cols, key=f"{key_prefix}_fcols")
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
st.caption("Modern Namibian Dollar (N$) spending tracker — Year/Month/Week/Day drill-downs, price-history log, auto-cheapest shopping lists and live budgets.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

if st.button("Refresh Data from Google Sheets"):
    clear_all_caches()
    st.rerun()

list_options = get_list_options()
budget_cats = get_budget_categories()

tab_scan, tab_add, tab_drill, tab_items, tab_price, tab_lists, tab_db, tab_shopping, tab_budget = st.tabs(
    [
        "Scan",
        "Add Manually",
        "Year / Week Drill-Down",
        "Items Database",
        "Price History",
        "Custom Lists",
        "Database & Delete",
        "Smart Shopping List",
        "Budgets",
    ]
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
            live_disc, live_total = float(disc_s.sum()), float(tot_s.sum())
        else:
            live_disc, live_total = 0.0, float(h.get("grand_total", 0.0))

        t1, t2, t3, t4 = st.columns(4)
        h["subtotal"] = t1.number_input("Subtotal (N$)", value=float(h.get("subtotal", live_total + live_disc)), step=0.01)
        h["discount_total"] = t2.number_input("Discount Total (N$)", value=float(h.get("discount_total", live_disc)), step=0.01)
        h["vat_amount"] = t3.number_input("VAT Amount (N$)", value=float(h.get("vat_amount", 0.0)), step=0.01)
        h["grand_total"] = t4.number_input("Grand Total (N$)", value=float(h.get("grand_total", live_total)), step=0.01)

        if st.session_state.get("pending_dup_confirm"):
            st.warning(f"Duplicate detected: {h['store']} on {h['date']} for {fmt_n(h['grand_total'])}.")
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
        m_store = c2.text_input("Store / Shop", placeholder="e.g. Checkers, Spar, WB Hardware")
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

# ---------------- TAB 3: YEAR / WEEK DRILL-DOWN ----------------
with tab_drill:
    st.subheader("Year (Jan–Dec) & 7-Day Week Drill-Down")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("No line items saved yet.")
        else:
            df = items_df.copy()
            df["dt"] = pd.to_datetime(df["date"], errors="coerce")
            df["year"] = df["dt"].dt.year.fillna(0).astype(int)
            df["month_num"] = df["dt"].dt.month.fillna(0).astype(int)
            df["month_name"] = df["dt"].dt.strftime("%B")
            df["week"] = df["dt"].dt.strftime("%Y-W%V")
            df["day"] = df["dt"].dt.strftime("%Y-%m-%d (%a)")
            df["qty_num"] = clean_num(df.get("quantity", pd.Series([0] * len(df))))
            df["unit_num"] = clean_num(df.get("unit_price", pd.Series([0] * len(df))))
            df["disc_num"] = clean_num(df.get("discount", pd.Series([0] * len(df))))
            df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
            df["cat"] = df.get("item_category", "Other").replace("", "Other").fillna("Other")
            df["name"] = df.get("standard_name", df.get("raw_item_name", "")).astype(str).str.strip()

            view_mode = st.radio("Drill-down view", ["Year (January–December)", "Week (7-Day Breakdown)"], horizontal=True)

            if view_mode == "Year (January–December)":
                years = sorted([y for y in df["year"].unique().tolist() if y > 0], reverse=True)
                sel_year = st.selectbox("Select Year", years)
                y_df = df[df["year"] == sel_year].copy()

                m1, m2, m3 = st.columns(3)
                m1.metric(f"{sel_year} Total Spent", fmt_n(y_df["tot_num"].sum()))
                m2.metric("Total Quantity", f"{y_df['qty_num'].sum():,.2f}")
                m3.metric("Total Discounts", fmt_n(y_df["disc_num"].sum()))

                # January to December bar chart & table
                months_order = [
                    (1, "January"), (2, "February"), (3, "March"), (4, "April"),
                    (5, "May"), (6, "June"), (7, "July"), (8, "August"),
                    (9, "September"), (10, "October"), (11, "November"), (12, "December"),
                ]
                m_rows = []
                for m_num, m_name in months_order:
                    sub = y_df[y_df["month_num"] == m_num]
                    m_rows.append(
                        {
                            "month": m_name,
                            "quantity": round(float(sub["qty_num"].sum()), 2),
                            "unit_price_sum": float(sub["unit_num"].sum()),
                            "discount": float(sub["disc_num"].sum()),
                            "total_spent": float(sub["tot_num"].sum()),
                        }
                    )
                m_summary = pd.DataFrame(m_rows)
                st.bar_chart(m_summary.set_index("month")["total_spent"])

                disp_m = m_summary.copy()
                for c in ["unit_price_sum", "discount", "total_spent"]:
                    disp_m[c] = disp_m[c].map(fmt_n)
                st.dataframe(
                    append_totals_row(disp_m, ["quantity", "unit_price_sum", "discount", "total_spent"], "month", ["unit_price_sum", "discount", "total_spent"]),
                    use_container_width=True,
                    hide_index=True,
                )

                st.divider()
                st.markdown("### Expandable Categories by Month (Alphabetical)")
                active_months = sorted(y_df["month_num"].unique().tolist())
                if active_months:
                    sel_m_name = st.selectbox(
                        "Inspect month categories",
                        [dict(months_order)[m] for m in active_months],
                        index=len(active_months) - 1,
                    )
                    sel_m_num = {v: k for k, v in months_order}[sel_m_name]
                    m_df = y_df[y_df["month_num"] == sel_m_num].copy()
                    for cat_name in sorted(m_df["cat"].unique().tolist()):
                        c_df = m_df[m_df["cat"] == cat_name].sort_values("name")
                        with st.expander(f"{cat_name} — {fmt_n(c_df['tot_num'].sum())} ({len(c_df)} items)"):
                            t_df = c_df[["date", "store", "name", "quantity", "unit_price", "discount", "total_price"]].copy()
                            t_df = append_totals_row(t_df, ["quantity", "unit_price", "discount", "total_price"], "date", ["unit_price", "discount", "total_price"])
                            st.dataframe(t_df, use_container_width=True, hide_index=True)

            else:
                weeks = sorted([w for w in df["week"].dropna().unique().tolist() if w], reverse=True)
                sel_week = st.selectbox("Select Week", weeks)
                w_df = df[df["week"] == sel_week].copy()

                w1, w2, w3 = st.columns(3)
                w1.metric(f"{sel_week} Total Spent", fmt_n(w_df["tot_num"].sum()))
                w2.metric("Total Quantity", f"{w_df['qty_num'].sum():,.2f}")
                w3.metric("Unique Stores", f"{w_df['store'].nunique()}")

                d_sum = w_df.groupby("day", as_index=False)["tot_num"].sum().sort_values("day")
                st.bar_chart(d_sum.set_index("day")["tot_num"])

                for d_label in sorted(w_df["day"].unique().tolist()):
                    sub_d = w_df[w_df["day"] == d_label].sort_values(["store", "name"])
                    with st.expander(f"{d_label} — {fmt_n(sub_d['tot_num'].sum())} ({len(sub_d)} items)"):
                        disp_d = sub_d[["store", "name", "cat", "quantity", "unit_price", "discount", "total_price"]].copy()
                        disp_d = append_totals_row(disp_d, ["quantity", "unit_price", "discount", "total_price"], "store", ["unit_price", "discount", "total_price"])
                        st.dataframe(disp_d, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load drill-down: {exc}")

# ---------------- TAB 4: ITEMS DATABASE ----------------
with tab_items:
    st.subheader("Items Database — Frequency, Quantities & Totals")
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
                    min_unit_num=("unit_num", "min"),
                    avg_unit_num=("unit_num", "mean"),
                    total_spent_num=("tot_num", "sum"),
                )
                .sort_values("name")
            )
            agg["min_unit_price"] = agg["min_unit_num"].map(fmt_n)
            agg["avg_unit_price"] = agg["avg_unit_num"].map(fmt_n)
            agg["total_spent"] = agg["total_spent_num"].map(fmt_n)

            shown = filter_search_sort(
                agg[["name", "times_purchased", "total_qty", "min_unit_price", "avg_unit_price", "total_spent"]],
                "items_catalogue",
                default_sort="name",
            )
            st.dataframe(
                append_totals_row(shown, ["times_purchased", "total_qty", "total_spent"], "name", ["total_spent"]),
                use_container_width=True,
                hide_index=True,
            )
    except Exception as exc:
        st.error(f"Could not build Items Database: {exc}")

# ---------------- TAB 5: PRICE HISTORY ----------------
with tab_price:
    st.subheader("Item Price History Across Time")
    try:
        ph_df = cached_load("Price_History")
        if ph_df.empty:
            st.info("No price changes logged yet. Whenever a newly scanned or manual item has a different unit price at the same store, it will be logged here automatically.")
        else:
            shown = filter_search_sort(ph_df, "price_hist", default_sort="date_changed")
            st.dataframe(shown, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load Price_History: {exc}")

# ---------------- TAB 6: CUSTOM LISTS ----------------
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
        if not items_df.empty:
            df = items_df.copy()
            df["sheet_row"] = df.index + 2
            df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
            df["qty_num"] = clean_num(df.get("quantity", pd.Series([0] * len(df))))
            df["list_name"] = df.get("list_name", "Unassigned").replace("", "Unassigned").fillna("Unassigned")

            roll = (
                df.groupby("list_name", as_index=False)
                .agg(items_count=("tot_num", "count"), total_qty=("qty_num", "sum"), spent_num=("tot_num", "sum"))
                .sort_values("list_name")
            )
            roll["total_spent"] = roll["spent_num"].map(fmt_n)
            st.dataframe(
                append_totals_row(roll[["list_name", "items_count", "total_qty", "total_spent"]], ["items_count", "total_qty", "total_spent"], "list_name", ["total_spent"]),
                use_container_width=True,
                hide_index=True,
            )

            rep = st.selectbox("Detailed report for list", list_options, index=list_options.index("Home Improvement") if "Home Improvement" in list_options else 0)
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

# ---------------- TAB 7: DATABASE & DELETE ----------------
with tab_db:
    st.subheader("Live Google Sheets Database & Duplicate Removal")
    table_choice = st.radio("Select sheet tab", ["Receipts", "Line_Items", "Budget_Feed", "Lists", "Budgets", "Price_History"], horizontal=True)
    try:
        raw_df = cached_load(table_choice)
        if raw_df.empty:
            st.info(f"No rows in {table_choice}.")
        else:
            filtered = filter_search_sort(raw_df, f"db_{table_choice}")
            if table_choice == "Receipts":
                disp = append_totals_row(filtered, ["subtotal", "discount_total", "vat_amount", "grand_total"], "receipt_id", ["subtotal", "discount_total", "vat_amount", "grand_total"])
            elif table_choice == "Line_Items":
                disp = append_totals_row(filtered, ["quantity", "unit_price", "discount", "total_price"], "receipt_id", ["unit_price", "discount", "total_price"])
            elif table_choice == "Budget_Feed":
                disp = append_totals_row(filtered, ["amount"], "date", ["amount"])
            elif table_choice == "Budgets":
                disp = append_totals_row(filtered, ["monthly_limit"], "category", ["monthly_limit"])
            elif table_choice == "Lists":
                disp = append_totals_row(filtered, ["target_budget"], "list_name", ["target_budget"])
            else:
                disp = filtered
            st.dataframe(disp, use_container_width=True, hide_index=True)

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
                chosen_del = st.selectbox("Select receipt to remove everywhere", del_labels)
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

# ---------------- TAB 8: SMART SHOPPING LIST ----------------
with tab_shopping:
    st.subheader("Smart Shopping List — Auto-Cheapest Shop & Variants")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("Scan receipts or add items first.")
        else:
            df = items_df.copy()
            df["unit_num"] = clean_num(df["unit_price"])
            df["name"] = df.get("standard_name", df.get("raw_item_name", "")).astype(str).str.strip()
            df = df[df["unit_num"] > 0].copy()

            # Build best price per item + count of shops compared
            shop_counts = df.groupby("name")["store"].nunique().to_dict()
            best = (
                df.sort_values("unit_num")
                .groupby("name", as_index=False)
                .first()[["name", "store", "pack_size", "unit_num"]]
            )
            best["shops_compared"] = best["name"].map(shop_counts)

            search_kw = st.text_input("Search database item (e.g. bread, milk, eggs)", placeholder="Type to see variants and shops...")
            matching_opts = df.copy()
            if search_kw.strip():
                q = search_kw.strip().lower()
                matching_opts = matching_opts[matching_opts["name"].str.lower().str.contains(q, na=False)]

            option_labels = sorted(
                list({
                    f"{r['name']} — {r['store']} ({fmt_n(r['unit_num'])})"
                    for _, r in matching_opts.iterrows()
                })
            )
            chosen_variants = st.multiselect("Pick exact item variant & shop (optional)", option_labels)

            if st.button("Auto-Generate Cheapest Shopping List", type="primary"):
                st.session_state["auto_shop_df"] = best.copy()

            if "auto_shop_df" in st.session_state:
                plan = st.session_state["auto_shop_df"].copy()
                plan["qty"] = 1.0
                plan["est_total"] = plan["unit_num"] * plan["qty"]
                plan["unit_price"] = plan["unit_num"].map(fmt_n)
                plan["total"] = plan["est_total"].map(fmt_n)

                def _style_cheapest(row):
                    if int(row["shops_compared"]) > 1:
                        return ["color: #16a34a; font-weight: 600;"] * len(row)
                    return ["color: inherit;"] * len(row)

                styled = (
                    plan[["name", "store", "pack_size", "shops_compared", "qty", "unit_price", "total"]]
                    .sort_values("name")
                    .style.apply(_style_cheapest, axis=1)
                )
                st.caption("Green = cheapest match across multiple shops. Standard text = single-shop item (no comparison yet).")
                st.dataframe(styled, use_container_width=True, hide_index=True)
                st.metric("Estimated Cheapest Total", fmt_n(plan["est_total"].sum()))

            if chosen_variants:
                st.markdown("**Your Selected Variants**")
                for cv in chosen_variants:
                    st.write(f"- {cv}")
    except Exception as exc:
        st.error(f"Could not build smart shopping list: {exc}")

# ---------------- TAB 9: BUDGETS ----------------
with tab_budget:
    st.subheader("Budgets vs Actual (Weekly / Monthly / Yearly)")
    try:
        bf_df = cached_load("Budget_Feed")
        b_df = cached_load("Budgets")

        with st.expander("Set / Update a Budget Target"):
            with st.form("upsert_budget_form", clear_on_submit=True):
                bc1, bc2, bc3 = st.columns(3)
                b_cat = bc1.text_input("Category Name", placeholder="e.g. Groceries")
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
                rows_out.append(
                    {
                        "category": cat,
                        "target": fmt_n(tgt),
                        "actual": fmt_n(act),
                        "variance": fmt_n(var),
                        "status": "Overspent" if (tgt > 0 and act > tgt) else "Under / On Target",
                    }
                )
            b1, b2, b3 = st.columns(3)
            b1.metric(f"{window} Target Total", fmt_n(tot_tgt))
            b2.metric(f"{window} Actual Total", fmt_n(tot_act))
            b3.metric("Remaining / Variance", fmt_n(tot_tgt - tot_act))
            st.dataframe(pd.DataFrame(rows_out), use_container_width=True, hide_index=True)

            st.divider()
            bf_labels = [
                f"Row {int(r['sheet_row'])}: {r.get('date', '')} | {r.get('description', '')} | {fmt_n(r['amt_num'])} [Now: {r.get('category', '')}]"
                for _, r in bf.iterrows()
            ]
            chosen_bf = st.selectbox("Select Budget_Feed entry to move", bf_labels)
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
