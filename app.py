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
    .stButton > button {
        width: 100%;
        border-radius: 12px;
        padding: 0.65rem 1rem;
        font-weight: 600;
    }
    [data-testid="stMetric"] {
        background: linear-gradient(135deg, rgba(16, 185, 129, 0.08), rgba(59, 130, 246, 0.06));
        border: 1px solid rgba(148, 163, 184, 0.25);
        border-radius: 14px;
        padding: 14px 16px;
    }
    [data-testid="stMetricValue"] { font-size: 1.25rem; font-weight: 700; }
    .pinned-total-bar {
        position: sticky;
        top: 0;
        z-index: 20;
        background: #eef6f0;
        color: #0f172a;
        border: 1px solid #86efac;
        border-left: 5px solid #16a34a;
        border-radius: 10px;
        padding: 10px 16px;
        margin: 8px 0 12px 0;
        font-weight: 700;
        display: flex;
        flex-wrap: wrap;
        gap: 18px;
    }
    .budget-track {
        width: 100%;
        height: 12px;
        background: #e2e8f0;
        border-radius: 999px;
        overflow: hidden;
        margin: 6px 0 14px 0;
    }
    .budget-fill-ok {
        height: 100%;
        background: #16a34a;
        border-radius: 999px;
    }
    .budget-fill-over {
        height: 100%;
        background: #dc2626;
        border-radius: 999px;
    }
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


def render_pinned_totals(items: list[tuple[str, str]]) -> None:
    spans = "".join(f"<span>{label}: <u>{value}</u></span>" for label, value in items)
    st.markdown(f'<div class="pinned-total-bar">📌 Totals → {spans}</div>', unsafe_allow_html=True)


def style_shaded_totals_df(
    df: pd.DataFrame,
    sum_cols: list[str],
    label_col: str | None = None,
    currency_cols: list[str] | None = None,
):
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
    combined = pd.concat([out, pd.DataFrame([total_row])], ignore_index=True)
    last_idx = len(combined) - 1

    def _shade_last(row):
        if row.name == last_idx:
            return ["background-color: #dcfce7; color: #052e16; font-weight: 700;"] * len(row)
        return [""] * len(row)

    return combined.style.apply(_shade_last, axis=1)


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
    search_q = c1.text_input("🔎 Search all columns", key=f"{key_prefix}_search", placeholder="Store, item, brand, list, city...")
    sort_col = c2.selectbox("↕️ Sort by", cols, index=def_idx, key=f"{key_prefix}_sort_col")
    sort_asc = c3.selectbox("Order", ["Descending", "Ascending"] if def_col == "date" else ["Ascending", "Descending"], key=f"{key_prefix}_sort_ord") == "Ascending"

    out = df.copy()
    with st.expander("🎛️ Filter columns", expanded=False):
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


st.title("🧾 Smart Receipt Scanner")
st.caption("Namibian Dollar (N$) tracker — calendar drill-downs, pinned totals, price-history log, smart shopping lists and colour-coded budgets.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

if st.button("🔄 Refresh Data from Google Sheets"):
    clear_all_caches()
    st.rerun()

list_options = get_list_options()
budget_cats = get_budget_categories()

tab_scan, tab_add, tab_drill, tab_items, tab_price, tab_lists, tab_db, tab_shopping, tab_budget = st.tabs(
    [
        "📷 Scan",
        "➕ Add Manually",
        "📅 Calendar Drill-Down",
        "📦 Items Database",
        "📈 Price History",
        "🗂️ Custom Lists",
        "🗄️ Database & Delete",
        "🛒 Smart Shopping List",
        "🎯 Budgets",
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
            render_pinned_totals([("Qty", f"{qty_s.sum():,.2f}"), ("Discounts", fmt_n(live_disc)), ("Line Total", fmt_n(live_total))])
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
                for k in ["parsed_header", "parsed_items", "pending_dup_confirm"]:
                    st.session_state.pop(k, None)
                st.success(f"Saved duplicate receipt as {rid}.")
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
                    st.session_state.pop("parsed_header", None)
                    st.session_state.pop("parsed_items", None)
                    st.success(f"Saved as {rid} ({fmt_n(h['grand_total'])}).")
                    st.rerun()

# ---------------- TAB 2: ADD MANUALLY ----------------
with tab_add:
    st.subheader("Add an Item or Purchase Manually")
    with st.form("manual_item_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        m_date = c1.date_input("Date", value=date.today()).isoformat()
        m_item = c2.text_input("Item Name", placeholder="e.g. Brown Bread 700g")
        m_store = c3.text_input("Store / Shop", placeholder="e.g. Checkers, Spar, WB Hardware")

        c4, c5, c6, c7 = st.columns(4)
        m_qty = c4.number_input("Quantity", min_value=0.01, value=1.0, step=1.0)
        m_unit = c5.number_input("Unit Price (N$)", min_value=0.0, value=0.0, step=0.01)
        m_disc = c6.number_input("Discount (N$)", min_value=0.0, value=0.0, step=0.01)
        m_total = round(m_qty * m_unit - m_disc, 2)
        c7.metric("Line Total", fmt_n(m_total))

        c8, c9, c10, c11 = st.columns(4)
        m_brand = c8.text_input("Brand", value="Unknown")
        m_cat = c9.selectbox("Budget Category", budget_cats)
        m_pack = c10.text_input("Pack Size / Unit", placeholder="e.g. 2L, 700g")
        m_list = c11.selectbox("Assign to List", list_options)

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

# ---------------- TAB 3: CALENDAR DRILL-DOWN ----------------
with tab_drill:
    st.subheader("📅 Year (Jan–Dec), 7-Day Week & Single-Day Drill-Down")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("No line items saved yet.")
        else:
            df = items_df.copy()
            df["dt"] = pd.to_datetime(df["date"], errors="coerce")
            df["year"] = df["dt"].dt.year.fillna(0).astype(int)
            df["month_num"] = df["dt"].dt.month.fillna(0).astype(int)
            df["qty_num"] = clean_num(df.get("quantity", pd.Series([0] * len(df))))
            df["unit_num"] = clean_num(df.get("unit_price", pd.Series([0] * len(df))))
            df["disc_num"] = clean_num(df.get("discount", pd.Series([0] * len(df))))
            df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
            df["cat"] = df.get("item_category", "Other").replace("", "Other").fillna("Other")
            df["name"] = df.get("standard_name", df.get("raw_item_name", "")).astype(str).str.strip()

            today = date.today()
            current_monday = today - timedelta(days=today.weekday())

            view_mode = st.radio(
                "View mode",
                ["Year (Jan–Dec Tree)", "Week (Mon–Sun Calendar)", "Day (Single-Day Breakdown)"],
                horizontal=True,
            )

            if view_mode == "Year (Jan–Dec Tree)":
                years = sorted([y for y in df["year"].unique().tolist() if y > 0], reverse=True)
                default_y_idx = years.index(today.year) if today.year in years else 0
                sel_year = st.selectbox("Select Year", years or [today.year], index=default_y_idx)
                y_df = df[df["year"] == sel_year].copy()

                render_pinned_totals([
                    (f"{sel_year} Spend", fmt_n(y_df["tot_num"].sum())),
                    ("Quantity", f"{y_df['qty_num'].sum():,.2f}"),
                    ("Discounts", fmt_n(y_df["disc_num"].sum())),
                ])

                months_order = [
                    (1, "January"), (2, "February"), (3, "March"), (4, "April"),
                    (5, "May"), (6, "June"), (7, "July"), (8, "August"),
                    (9, "September"), (10, "October"), (11, "November"), (12, "December"),
                ]
                m_rows = []
                for m_num, m_name in months_order:
                    sub = y_df[y_df["month_num"] == m_num]
                    m_rows.append({
                        "Month": m_name,
                        "Quantity": round(float(sub["qty_num"].sum()), 2),
                        "Unit Price Sum": float(sub["unit_num"].sum()),
                        "Discount": float(sub["disc_num"].sum()),
                        "Total Spent": float(sub["tot_num"].sum()),
                    })
                m_summary = pd.DataFrame(m_rows)
                st.bar_chart(m_summary.set_index("Month")["Total Spent"], horizontal=False)

                disp_m = m_summary.copy()
                for c in ["Unit Price Sum", "Discount", "Total Spent"]:
                    disp_m[c] = disp_m[c].map(fmt_n)
                st.dataframe(
                    style_shaded_totals_df(disp_m, ["Quantity", "Unit Price Sum", "Discount", "Total Spent"], "Month", ["Unit Price Sum", "Discount", "Total Spent"]),
                    use_container_width=True,
                    hide_index=True,
                )

                st.divider()
                ec1, ec2, ec3 = st.columns([2, 1, 1])
                sel_m_name = ec1.selectbox("Month to expand", [m[1] for m in months_order], index=today.month - 1)
                if ec2.button("Expand All Categories"):
                    st.session_state["expand_all_cats"] = True
                if ec3.button("Collapse All"):
                    st.session_state["expand_all_cats"] = False
                expand_default = bool(st.session_state.get("expand_all_cats", False))

                sel_m_num = {v: k for k, v in months_order}[sel_m_name]
                m_df = y_df[y_df["month_num"] == sel_m_num].copy()
                if m_df.empty:
                    st.info(f"No items recorded for {sel_m_name} {sel_year}.")
                else:
                    for cat_name in sorted(m_df["cat"].unique().tolist()):
                        c_df = m_df[m_df["cat"] == cat_name].sort_values(["date", "name"], ascending=[False, True])
                        with st.expander(f"{cat_name} — {fmt_n(c_df['tot_num'].sum())} ({len(c_df)} items)", expanded=expand_default):
                            ordered = pd.DataFrame({
                                "Date": c_df["date"],
                                "Item Name": c_df["name"],
                                "Quantity": c_df["qty_num"],
                                "Store": c_df["store"],
                                "Unit Price": c_df["unit_num"].map(fmt_n),
                                "Discount": c_df["disc_num"].map(fmt_n),
                                "Total": c_df["tot_num"].map(fmt_n),
                            })
                            st.dataframe(
                                style_shaded_totals_df(ordered, ["Quantity", "Unit Price", "Discount", "Total"], "Date", ["Unit Price", "Discount", "Total"]),
                                use_container_width=True,
                                hide_index=True,
                            )

            elif view_mode == "Week (Mon–Sun Calendar)":
                picked = st.date_input("Pick a date in the week (snaps to Monday–Sunday)", value=current_monday)
                wk_start = picked - timedelta(days=picked.weekday())
                wk_num = wk_start.strftime("%Y-W%V")
                st.caption(f"Week **{wk_num}** ({wk_start.isoformat()} to {(wk_start + timedelta(days=6)).isoformat()})")

                day_rows = []
                all_wk_frames = []
                for offset in range(7):
                    d_obj = wk_start + timedelta(days=offset)
                    d_str = d_obj.isoformat()
                    sub = df[df["dt"].dt.date == d_obj]
                    if not sub.empty:
                        all_wk_frames.append(sub)
                    day_rows.append({
                        "Day": f"{d_obj.strftime('%a')} ({d_str})",
                        "Quantity": round(float(sub["qty_num"].sum()), 2) if not sub.empty else 0.0,
                        "Discount": float(sub["disc_num"].sum()) if not sub.empty else 0.0,
                        "Total": float(sub["tot_num"].sum()) if not sub.empty else 0.0,
                    })
                wk_summary = pd.DataFrame(day_rows)
                wk_total = float(wk_summary["Total"].sum())
                render_pinned_totals([
                    ("Week Total", fmt_n(wk_total)),
                    ("Total Qty", f"{wk_summary['Quantity'].sum():,.2f}"),
                    ("Total Discounts", fmt_n(wk_summary["Discount"].sum())),
                ])

                st.bar_chart(wk_summary.set_index("Day")["Total"], horizontal=True)
                disp_wk = wk_summary.copy()
                disp_wk["Discount"] = disp_wk["Discount"].map(fmt_n)
                disp_wk["Total"] = disp_wk["Total"].map(fmt_n)
                st.dataframe(
                    style_shaded_totals_df(disp_wk, ["Quantity", "Discount", "Total"], "Day", ["Discount", "Total"]),
                    use_container_width=True,
                    hide_index=True,
                )

                if all_wk_frames:
                    wk_items = pd.concat(all_wk_frames, ignore_index=True).sort_values(["date", "name"], ascending=[False, True])
                    ordered_wk = pd.DataFrame({
                        "Date": wk_items["date"],
                        "Item Name": wk_items["name"],
                        "Quantity": wk_items["qty_num"],
                        "Store": wk_items["store"],
                        "Unit Price": wk_items["unit_num"].map(fmt_n),
                        "Discount": wk_items["disc_num"].map(fmt_n),
                        "Total": wk_items["tot_num"].map(fmt_n),
                    })
                    st.markdown("**Week Items Breakdown**")
                    st.dataframe(
                        style_shaded_totals_df(ordered_wk, ["Quantity", "Unit Price", "Discount", "Total"], "Date", ["Unit Price", "Discount", "Total"]),
                        use_container_width=True,
                        hide_index=True,
                    )

            else:
                sel_day = st.date_input("Select Day", value=today)
                d_df = df[df["dt"].dt.date == sel_day].sort_values(["name", "store"])
                render_pinned_totals([
                    (f"{sel_day.isoformat()} Spend", fmt_n(d_df["tot_num"].sum())),
                    ("Items", f"{len(d_df)}"),
                    ("Quantity", f"{d_df['qty_num'].sum():,.2f}"),
                ])
                if d_df.empty:
                    st.info(f"No purchases recorded on {sel_day.isoformat()} — Total: N$ 0.00.")
                else:
                    ordered_d = pd.DataFrame({
                        "Date": d_df["date"],
                        "Item Name": d_df["name"],
                        "Quantity": d_df["qty_num"],
                        "Store": d_df["store"],
                        "Unit Price": d_df["unit_num"].map(fmt_n),
                        "Discount": d_df["disc_num"].map(fmt_n),
                        "Total": d_df["tot_num"].map(fmt_n),
                    })
                    st.dataframe(
                        style_shaded_totals_df(ordered_d, ["Quantity", "Unit Price", "Discount", "Total"], "Date", ["Unit Price", "Discount", "Total"]),
                        use_container_width=True,
                        hide_index=True,
                    )
    except Exception as exc:
        st.error(f"Could not load calendar drill-down: {exc}")

# ---------------- TAB 4: ITEMS DATABASE ----------------
with tab_items:
    st.subheader("📦 Items Database")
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
            agg["Min Unit Price"] = agg["min_unit_num"].map(fmt_n)
            agg["Avg Unit Price"] = agg["avg_unit_num"].map(fmt_n)
            agg["Total Spent"] = agg["total_spent_num"].map(fmt_n)

            shown = filter_search_sort(
                agg[["name", "times_purchased", "total_qty", "Min Unit Price", "Avg Unit Price", "Total Spent"]],
                "items_catalogue",
                default_sort="name",
            )
            render_pinned_totals([
                ("Unique Items", f"{len(shown)}"),
                ("Total Qty", f"{shown['total_qty'].sum():,.2f}"),
                ("Total Spent", fmt_n(agg["total_spent_num"].sum())),
            ])
            st.dataframe(
                style_shaded_totals_df(shown, ["times_purchased", "total_qty", "Total Spent"], "name", ["Total Spent"]),
                use_container_width=True,
                hide_index=True,
            )
    except Exception as exc:
        st.error(f"Could not build Items Database: {exc}")

# ---------------- TAB 5: PRICE HISTORY ----------------
with tab_price:
    st.subheader("📈 Price History Across Time")
    try:
        ph_df = cached_load("Price_History")
        if ph_df.empty:
            st.info("No price changes logged yet.")
        else:
            shown = filter_search_sort(ph_df, "price_hist", default_sort="date_changed")
            render_pinned_totals([("Price Changes", f"{len(shown)}")])
            st.dataframe(shown, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not load Price_History: {exc}")

# ---------------- TAB 6: CUSTOM LISTS ----------------
with tab_lists:
    st.subheader("🗂️ Custom Lists & Spend Reports")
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
            roll["Total Spent"] = roll["spent_num"].map(fmt_n)
            render_pinned_totals([("All Lists Total", fmt_n(df["tot_num"].sum())), ("Total Qty", f"{df['qty_num'].sum():,.2f}")])
            st.dataframe(
                style_shaded_totals_df(roll[["list_name", "items_count", "total_qty", "Total Spent"]], ["items_count", "total_qty", "Total Spent"], "list_name", ["Total Spent"]),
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
                pct = min((sub_total / target_val) * 100, 100.0)
                fill_cls = "budget-fill-over" if sub_total > target_val else "budget-fill-ok"
                st.markdown(f'<div class="budget-track"><div class="{fill_cls}" style="width:{pct:.1f}%"></div></div>', unsafe_allow_html=True)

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
    st.subheader("🗄️ Live Google Sheets Database & Duplicate Removal")
    table_choice = st.radio("Select sheet tab", ["Receipts", "Line_Items", "Budget_Feed", "Lists", "Budgets", "Price_History"], horizontal=True)
    try:
        raw_df = cached_load(table_choice)
        if raw_df.empty:
            st.info(f"No rows in {table_choice}.")
        else:
            filtered = filter_search_sort(raw_df, f"db_{table_choice}")
            if table_choice == "Receipts":
                render_pinned_totals([
                    ("Subtotal", fmt_n(clean_num(filtered.get("subtotal", pd.Series([0]))).sum())),
                    ("VAT", fmt_n(clean_num(filtered.get("vat_amount", pd.Series([0]))).sum())),
                    ("Grand Total", fmt_n(clean_num(filtered.get("grand_total", pd.Series([0]))).sum())),
                ])
                disp = style_shaded_totals_df(filtered, ["subtotal", "discount_total", "vat_amount", "grand_total"], "receipt_id", ["subtotal", "discount_total", "vat_amount", "grand_total"])
            elif table_choice == "Line_Items":
                render_pinned_totals([
                    ("Quantity", f"{clean_num(filtered.get('quantity', pd.Series([0]))).sum():,.2f}"),
                    ("Total", fmt_n(clean_num(filtered.get("total_price", pd.Series([0]))).sum())),
                ])
                disp = style_shaded_totals_df(filtered, ["quantity", "unit_price", "discount", "total_price"], "receipt_id", ["unit_price", "discount", "total_price"])
            elif table_choice == "Budget_Feed":
                render_pinned_totals([("Budget Feed Total", fmt_n(clean_num(filtered.get("amount", pd.Series([0]))).sum()))])
                disp = style_shaded_totals_df(filtered, ["amount"], "date", ["amount"])
            elif table_choice == "Budgets":
                render_pinned_totals([("Monthly Targets", fmt_n(clean_num(filtered.get("monthly_limit", pd.Series([0]))).sum()))])
                disp = style_shaded_totals_df(filtered, ["monthly_limit"], "category", ["monthly_limit"])
            elif table_choice == "Lists":
                render_pinned_totals([("List Targets", fmt_n(clean_num(filtered.get("target_budget", pd.Series([0]))).sum()))])
                disp = style_shaded_totals_df(filtered, ["target_budget"], "list_name", ["target_budget"])
            else:
                disp = filtered
            st.dataframe(disp, use_container_width=True, hide_index=True)

            if table_choice == "Receipts":
                st.divider()
                dups = find_duplicate_receipts(raw_df)
                if not dups.empty:
                    st.warning(f"Found {len(dups)} potential duplicate receipt rows.")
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
    st.subheader("🛒 Smart Shopping List — Auto-Cheapest Shop & Variants")
    try:
        items_df = cached_load("Line_Items")
        if items_df.empty:
            st.info("Scan receipts or add items first.")
        else:
            df = items_df.copy()
            df["unit_num"] = clean_num(df["unit_price"])
            df["name"] = df.get("standard_name", df.get("raw_item_name", "")).astype(str).str.strip()
            df = df[df["unit_num"] > 0].copy()

            shop_counts = df.groupby("name")["store"].nunique().to_dict()
            best = (
                df.sort_values("unit_num")
                .groupby("name", as_index=False)
                .first()[["name", "store", "pack_size", "unit_num"]]
            )
            best["shops_compared"] = best["name"].map(shop_counts)

            search_kw = st.text_input("Search database item (e.g. bread, milk, eggs)", placeholder="Type to filter variants and shops...")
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
                plan["Unit Price"] = plan["unit_num"].map(fmt_n)
                plan["Total"] = plan["est_total"].map(fmt_n)

                def _style_cheapest(row):
                    if int(row["shops_compared"]) > 1:
                        return ["color: #16a34a; font-weight: 700;"] * len(row)
                    return ["color: #0f172a;"] * len(row)

                view_plan = plan[["name", "store", "pack_size", "shops_compared", "qty", "Unit Price", "Total"]].sort_values("name")
                render_pinned_totals([("Estimated Cheapest Total", fmt_n(plan["est_total"].sum()))])
                st.caption("Green = cheapest across multiple shops. Dark text = single-shop item (no comparison yet).")
                st.dataframe(view_plan.style.apply(_style_cheapest, axis=1), use_container_width=True, hide_index=True)

            if chosen_variants:
                st.markdown("**Selected Variants**")
                for cv in chosen_variants:
                    st.write(f"- {cv}")
    except Exception as exc:
        st.error(f"Could not build smart shopping list: {exc}")

# ---------------- TAB 9: BUDGETS ----------------
with tab_budget:
    st.subheader("🎯 Budgets vs Actual (Green = Within, Red = Overspent)")
    try:
        bf_df = cached_load("Budget_Feed")
        b_df = cached_load("Budgets")

        with st.expander("✏️ Enter or Update Monthly Budget Targets"):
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
                opts = sorted(bf["month"].dropna().unique().tolist(), reverse=True)
                sel_val = st.selectbox("Select Month", opts)
                w_df = bf[bf["month"] == sel_val]
                factor = 1.0
            elif window == "Week":
                opts = sorted(bf["week"].dropna().unique().tolist(), reverse=True)
                sel_val = st.selectbox("Select Week", opts)
                w_df = bf[bf["week"] == sel_val]
                factor = 1.0 / 4.33
            else:
                opts = sorted(bf["year"].dropna().unique().tolist(), reverse=True)
                sel_val = st.selectbox("Select Year", opts)
                w_df = bf[bf["year"] == sel_val]
                factor = 12.0

            spent_map = w_df.groupby("category")["amt_num"].sum().to_dict()
            all_cats = sorted(set(budget_cats) | set(spent_map.keys()))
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

                over = tgt > 0 and act > tgt
                fill_cls = "budget-fill-over" if over else "budget-fill-ok"
                pct = min((act / tgt) * 100.0, 100.0) if tgt > 0 else (100.0 if act > 0 else 0.0)
                badge = "🔴 Overspent" if over else "🟢 Within Budget"
                st.markdown(f"**{cat}** — {badge} | Actual: **{fmt_n(act)}** / Target: **{fmt_n(tgt)}** (Variance: {fmt_n(var)})")
                st.markdown(f'<div class="budget-track"><div class="{fill_cls}" style="width:{pct:.1f}%"></div></div>', unsafe_allow_html=True)

            render_pinned_totals([
                (f"{window} Target", fmt_n(tot_tgt)),
                (f"{window} Actual", fmt_n(tot_act)),
                ("Variance", fmt_n(tot_tgt - tot_act)),
            ])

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
