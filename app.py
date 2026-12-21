from datetime import date, timedelta
import re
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
    update_line_item_field,
    update_line_item_list,
    update_receipt_metadata,
    upsert_budget_limit,
)

st.set_page_config(page_title="Smart Receipt Scanner", page_icon="🧾", layout="wide")

st.markdown(
    """
    <style>
    html, body, [data-testid="stAppViewContainer"], .main {
        overflow-x: hidden;
        max-width: 100vw;
    }
    /* ~5 cm desktop side margins while keeping mobile full-width */
    @media (min-width: 900px) {
        .block-container {
            padding-left: 4.5rem !important;
            padding-right: 4.5rem !important;
            max-width: 1420px !important;
        }
    }
    .stButton > button {
        width: 100%;
        border-radius: 10px;
        padding: 0.48rem 0.75rem;
        font-weight: 600;
        font-size: 0.9rem;
    }
    [data-testid="stMetric"] {
        background: linear-gradient(135deg, rgba(16, 185, 129, 0.09), rgba(59, 130, 246, 0.06));
        border: 1px solid rgba(148, 163, 184, 0.25);
        border-radius: 12px;
        padding: 12px 14px;
    }
    [data-testid="stMetricValue"] { font-size: 1.2rem; font-weight: 700; }
    .pinned-total-bar {
        position: sticky;
        top: 0;
        z-index: 20;
        background: #eef6f0;
        color: #0f172a;
        border: 1px solid #86efac;
        border-left: 5px solid #16a34a;
        border-radius: 10px;
        padding: 10px 14px;
        margin: 8px 0 12px 0;
        font-weight: 700;
        display: flex;
        flex-wrap: wrap;
        gap: 10px 18px;
    }
    .budget-track {
        width: 100%;
        height: 12px;
        background: #e2e8f0;
        border-radius: 999px;
        overflow: hidden;
        margin: 6px 0 14px 0;
    }
    .budget-fill-ok { height: 100%; background: #16a34a; border-radius: 999px; }
    .budget-fill-over { height: 100%; background: #dc2626; border-radius: 999px; }
    </style>
    """,
    unsafe_allow_html=True,
)

COUNTRY_OPTIONS = ["Namibia", "South Africa", "Botswana", "Zimbabwe", "Zambia", "Angola", "Other..."]
CITY_OPTIONS = ["Swakopmund", "Walvis Bay", "Windhoek", "Arandis", "Henties Bay", "Okahandja", "Oshakati", "Other..."]
PAYMENT_OPTIONS = ["Card", "Visa Card", "Credit Card", "Cash", "EFT", "Electronic Payment", "TransactionJunction", "Other..."]
CURRENCY_OPTIONS = ["NAD", "ZAR", "USD", "Other..."]

NAV_ITEMS = [
    ("scan", "📷 Scan"),
    ("add", "➕ Add Manually"),
    ("drill", "📅 Calendar"),
    ("years", "📆 Yearly Budgets"),
    ("stores", "🏪 Stores & Spend"),
    ("items", "📦 Items DB"),
    ("price", "📈 Price History"),
    ("lists", "🗂️ Custom Lists"),
    ("db", "🗄️ Database"),
    ("shopping", "🛒 Shopping List"),
    ("budget", "🎯 Budgets"),
]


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


def normalise_store_name(name: object) -> str:
    s = re.sub(r"\s+", " ", str(name or "").strip())
    low = s.lower()
    if low.startswith("wb hardware"):
        return "WB Hardware & Building Supplies"
    if low.startswith("wr hardware"):
        return "WR Hardware & Building Supplies"
    if "superspar" in low:
        return "Superspar & Tops"
    if "old khaki" in low:
        return "Old Khaki"
    return s or "Unknown Store"


def clean_phone_display(val: object) -> str:
    s = str(val or "").strip()
    if not s or s.lower() in {"error", "err", "n/a", "na", "none", "null", "unknown"}:
        return "Not available"
    return s


def dropdown_with_other(label: str, current_val: str, options: list[str], key_prefix: str) -> str:
    val = (current_val or "").strip()
    known = [o for o in options if o != "Other..."]
    if val in known:
        default_opt = val
    elif not val and "Namibia" in known and "Country" in label:
        default_opt = "Namibia"
    elif not val and "NAD" in known and "Currency" in label:
        default_opt = "NAD"
    else:
        default_opt = "Other..." if val else known[0]
    choice = st.selectbox(label, options, index=options.index(default_opt), key=f"{key_prefix}_sel")
    if choice == "Other...":
        custom = st.text_input(f"Enter {label}", value="" if val.lower() == "error" else val, key=f"{key_prefix}_other")
        return custom.strip()
    return choice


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
    if "#" not in out.columns:
        out.insert(0, "#", [str(i + 1) for i in range(len(out))])
    total_row = {c: "" for c in out.columns}
    lbl = label_col or [c for c in out.columns if c != "#"][0]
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


def render_chart(df: pd.DataFrame, x_col: str, y_col: str, key_prefix: str, default_type: str = "Vertical Bars") -> None:
    if df.empty:
        return
    ctype = st.radio(
        "Chart type",
        ["Vertical Bars", "Horizontal Bars", "Pie Chart"],
        index=["Vertical Bars", "Horizontal Bars", "Pie Chart"].index(default_type),
        horizontal=True,
        key=f"{key_prefix}_ctype",
    )
    plot_df = df.set_index(x_col)[[y_col]]
    if ctype == "Vertical Bars":
        st.bar_chart(plot_df, horizontal=False)
    elif ctype == "Horizontal Bars":
        st.bar_chart(plot_df, horizontal=True)
    else:
        try:
            import plotly.express as px
            fig = px.pie(df, names=x_col, values=y_col)
            st.plotly_chart(fig, use_container_width=True)
        except Exception:
            st.bar_chart(plot_df, horizontal=False)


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


def sort_and_filter_table(
    df: pd.DataFrame,
    key_prefix: str,
    default_sort: str = "chronological",
) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()
    c1, c2, c3 = st.columns([2, 1.3, 1])
    search_q = c1.text_input("🔎 Search", key=f"{key_prefix}_q", placeholder="Search item, store, notes...")

    sort_modes = ["Chronological (Newest at Bottom)", "Receipt Date (Newest First)", "Date Created", "Item / Name (A–Z)", "Total / Amount"]
    idx = 0 if default_sort == "chronological" else 3
    mode = c2.selectbox("↕️ Sort by", sort_modes, index=idx, key=f"{key_prefix}_sort")
    asc = c3.checkbox("Reverse order", value=False, key=f"{key_prefix}_rev")

    with st.expander("🎛️ Filter columns", expanded=False):
        fcols = st.multiselect("Columns", list(out.columns), key=f"{key_prefix}_fcols")
        for col in fcols:
            vals = sorted(out[col].dropna().astype(str).unique().tolist())
            if vals:
                chosen = st.multiselect(f"{col}", vals, key=f"{key_prefix}_fv_{col}")
                if chosen:
                    out = out[out[col].astype(str).isin(chosen)]

    if search_q.strip():
        q = search_q.strip().lower()
        out = out[out.astype(str).apply(lambda c: c.str.lower().str.contains(q, na=False)).any(axis=1)]

    if mode == "Chronological (Newest at Bottom)":
        if "date" in out.columns:
            out["_dt"] = pd.to_datetime(out["date"], errors="coerce")
            out = out.sort_values(["_dt"], ascending=not asc, na_position="last").drop(columns=["_dt"])
    elif mode == "Receipt Date (Newest First)":
        if "date" in out.columns:
            out["_dt"] = pd.to_datetime(out["date"], errors="coerce")
            out = out.sort_values(["_dt"], ascending=asc, na_position="last").drop(columns=["_dt"])
    elif mode == "Date Created" and "created_at" in out.columns:
        out = out.sort_values("created_at", ascending=not asc, na_position="last")
    elif mode == "Item / Name (A–Z)":
        target = next((c for c in ["standard_name", "Item Name", "name", "store"] if c in out.columns), out.columns[0])
        out = out.sort_values(target, ascending=not asc, na_position="last")
    elif mode == "Total / Amount":
        target = next((c for c in ["total_price", "grand_total", "amount", "Total"] if c in out.columns), None)
        if target:
            out["_num"] = clean_num(out[target])
            out = out.sort_values("_num", ascending=asc, na_position="last").drop(columns=["_num"])

    return out.reset_index(drop=True)


st.title("🧾 Smart Receipt Scanner")
st.caption("Namibian Dollar (N$) tracker — fly-in navigation, notes on every record, yearly budgets and anchored totals.")

if not GEMINI_API_KEY or not SHEET_ID or not GCP_SERVICE_ACCOUNT:
    st.error("Missing Streamlit Secrets. Configure GEMINI_API_KEY, SHEET_ID and gcp_service_account.")
    st.stop()

if "active_tab" not in st.session_state:
    st.session_state["active_tab"] = "scan"

# Fly-in sidebar menu + compact wrapping top chips
with st.sidebar:
    st.markdown("### 🧭 Menu")
    for key, label in NAV_ITEMS:
        if st.button(label, key=f"side_{key}", type="primary" if st.session_state["active_tab"] == key else "secondary"):
            st.session_state["active_tab"] = key
            st.rerun()
    st.divider()
    if st.button("🔄 Refresh Sheets"):
        clear_all_caches()
        st.rerun()

# Compact wrapping chips (no single-row horizontal scroll)
chip_cols = st.columns(6)
for i, (key, label) in enumerate(NAV_ITEMS[:6]):
    with chip_cols[i]:
        if st.button(label, key=f"top1_{key}", type="primary" if st.session_state["active_tab"] == key else "secondary"):
            st.session_state["active_tab"] = key
            st.rerun()
chip_cols2 = st.columns(5)
for i, (key, label) in enumerate(NAV_ITEMS[6:]):
    with chip_cols2[i]:
        if st.button(label, key=f"top2_{key}", type="primary" if st.session_state["active_tab"] == key else "secondary"):
            st.session_state["active_tab"] = key
            st.rerun()

active_tab = st.session_state["active_tab"]
list_options = get_list_options()
budget_cats = get_budget_categories()

# ---------------- SCAN (DEFAULT) ----------------
if active_tab == "scan":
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
            with st.spinner("Reading receipt with Gemini..."):
                parsed = parse_receipt_image(image_bytes, GEMINI_API_KEY)
                header_data = parsed.model_dump(exclude={"items"})
                header_data["image_ref"] = getattr(photo, "name", "")
                header_data["sync_to_budget"] = True
                header_data["notes"] = ""
                header_data["default_list_name"] = "Home Improvement" if header_data.get("receipt_category") == "Household & Utilities" else "Unassigned"
                st.session_state["parsed_header"] = header_data
                st.session_state["parsed_items"] = pd.DataFrame(
                    [{**i.model_dump(), "list_name": header_data["default_list_name"]} for i in parsed.items]
                )
                st.session_state["pending_dup_confirm"] = False

    if "parsed_header" in st.session_state and "parsed_items" in st.session_state:
        st.divider()
        h = st.session_state["parsed_header"]
        with st.container(border=True):
            c1, c2, c3 = st.columns(3)
            h["store"] = c1.text_input("Store", value=h.get("store", ""))
            h["date"] = c2.text_input("Date (YYYY-MM-DD)", value=h.get("date", ""))
            h["time"] = c3.text_input("Time (HH:MM)", value=h.get("time", ""))

            c4, c5, c6 = st.columns(3)
            h["branch_address"] = c4.text_input("Branch / Address", value=h.get("branch_address", ""))
            h["city_town"] = dropdown_with_other("City / Town", h.get("city_town", ""), CITY_OPTIONS, "scan_city")
            h["country"] = dropdown_with_other("Country", h.get("country", "Namibia"), COUNTRY_OPTIONS, "scan_country")

            c7, c8, c9 = st.columns(3)
            raw_phone = str(h.get("phone", "") or "").strip()
            phone_in = c7.text_input("Phone (blank if unavailable)", value="" if raw_phone.lower() in {"error", "err", "n/a", "none"} else raw_phone)
            h["phone"] = "" if phone_in.strip().lower() in {"error", "not available"} else phone_in.strip()
            h["vat_number"] = c8.text_input("VAT / Tax No.", value=h.get("vat_number", ""))
            h["invoice_number"] = c9.text_input("Invoice No.", value=h.get("invoice_number", ""))

            c10, c11, c12, c13 = st.columns(4)
            h["payment_method"] = dropdown_with_other("Payment Method", h.get("payment_method", "Card"), PAYMENT_OPTIONS, "scan_pay")
            h["currency"] = dropdown_with_other("Currency", h.get("currency", "NAD"), CURRENCY_OPTIONS, "scan_curr")
            h["receipt_category"] = c12.selectbox("Category", budget_cats, index=budget_cats.index(h.get("receipt_category")) if h.get("receipt_category") in budget_cats else 0)
            h["sync_to_budget"] = c13.toggle("Sync to Budget", value=bool(h.get("sync_to_budget", True)))
            h["notes"] = st.text_input("Receipt Notes", value=h.get("notes", ""), placeholder="Add notes for this receipt...")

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
            render_pinned_totals([("Qty", f"{qty_s.sum():,.2f}"), ("Discounts", fmt_n(live_disc)), ("Total", fmt_n(live_total))])
        else:
            live_disc, live_total = 0.0, float(h.get("grand_total", 0.0))

        t1, t2, t3, t4 = st.columns(4)
        h["subtotal"] = t1.number_input("Subtotal (N$)", value=float(h.get("subtotal", live_total + live_disc)), step=0.01)
        h["discount_total"] = t2.number_input("Discount (N$)", value=float(h.get("discount_total", live_disc)), step=0.01)
        h["vat_amount"] = t3.number_input("VAT (N$)", value=float(h.get("vat_amount", 0.0)), step=0.01)
        h["grand_total"] = t4.number_input("Grand Total (N$)", value=float(h.get("grand_total", live_total)), step=0.01)

        if st.session_state.get("pending_dup_confirm"):
            st.warning(f"Duplicate detected: {h['store']} on {h['date']} for {fmt_n(h['grand_total'])}.")
            dc1, dc2 = st.columns(2)
            if dc1.button("Accept & Save Anyway", type="primary"):
                rid = save_receipt_bundle(SHEET_ID, GCP_SERVICE_ACCOUNT, h, edited_items)
                clear_all_caches()
                for k in ["parsed_header", "parsed_items", "pending_dup_confirm"]:
                    st.session_state.pop(k, None)
                st.success(f"Saved as {rid}.")
                st.rerun()
            if dc2.button("Reject & Discard"):
                for k in ["parsed_header", "parsed_items", "pending_dup_confirm"]:
                    st.session_state.pop(k, None)
                st.rerun()
        else:
            if st.button("Save Receipt to Google Sheets", type="primary"):
                existing = cached_load("Receipts")
                if is_duplicate_receipt(existing, h["date"], h["time"], h["store"], h["grand_total"]):
                    st.session_state["pending_dup_confirm"] = True
                    st.rerun()
                else:
                    rid = save_receipt_bundle(SHEET_ID, GCP_SERVICE_ACCOUNT, h, edited_items)
                    clear_all_caches()
                    st.session_state.pop("parsed_header", None)
                    st.session_state.pop("parsed_items", None)
                    st.success(f"Saved as {rid} ({fmt_n(h['grand_total'])}).")
                    st.rerun()

# ---------------- ADD MANUALLY ----------------
elif active_tab == "add":
    st.subheader("➕ Add Item Manually")
    with st.form("manual_item_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        m_date = c1.date_input("Date", value=date.today()).isoformat()
        m_item = c2.text_input("Item Name", placeholder="e.g. Roof Sealant 5L")
        m_store = c3.text_input("Store", placeholder="e.g. WB Hardware")

        c4, c5, c6, c7 = st.columns(4)
        m_qty = c4.number_input("Quantity", min_value=0.01, value=1.0, step=1.0)
        m_unit = c5.number_input("Unit Price (N$)", min_value=0.0, value=0.0, step=0.01)
        m_disc = c6.number_input("Discount (N$)", min_value=0.0, value=0.0, step=0.01)
        m_total = round(m_qty * m_unit - m_disc, 2)
        c7.metric("Line Total", fmt_n(m_total))

        c8, c9, c10, c11 = st.columns(4)
        m_brand = c8.text_input("Brand", value="Unknown")
        m_cat = c9.selectbox("Category", budget_cats)
        m_pack = c10.text_input("Pack Size")
        m_list = c11.selectbox("List", list_options)

        c12, c13, c14 = st.columns(3)
        m_purpose = c12.selectbox("Purpose", PURPOSES)
        m_notes = c13.text_input("Notes")
        m_sync = c14.checkbox("Sync to Budget Feed", value=True)

        if st.form_submit_button("Save Item", type="primary") and m_store.strip() and m_item.strip():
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

# ---------------- CALENDAR DRILL-DOWN ----------------
elif active_tab == "drill":
    st.subheader("📅 Calendar Drill-Down (Year / Week / Day)")
    items_df = cached_load("Line_Items")
    if items_df.empty:
        st.info("No line items yet.")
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
        df["notes_clean"] = df.get("notes", "").fillna("").astype(str)

        today = date.today()
        current_monday = today - timedelta(days=today.weekday())
        mode = st.radio("Drill-down", ["Year (Jan–Dec)", "Week (Mon–Sun)", "Day"], horizontal=True)

        if mode == "Year (Jan–Dec)":
            years = sorted([y for y in df["year"].unique().tolist() if y > 0], reverse=True)
            sel_year = st.selectbox("Year", years or [today.year], index=years.index(today.year) if today.year in years else 0)
            y_df = df[df["year"] == sel_year].copy()
            render_pinned_totals([(f"{sel_year} Total", fmt_n(y_df["tot_num"].sum())), ("Qty", f"{y_df['qty_num'].sum():,.2f}")])

            months_order = [
                (1, "January"), (2, "February"), (3, "March"), (4, "April"),
                (5, "May"), (6, "June"), (7, "July"), (8, "August"),
                (9, "September"), (10, "October"), (11, "November"), (12, "December"),
            ]
            m_rows = []
            for m_num, m_name in months_order:
                sub = y_df[y_df["month_num"] == m_num]
                m_rows.append({"Month": m_name, "Qty": round(float(sub["qty_num"].sum()), 2), "Total": float(sub["tot_num"].sum())})
            m_df = pd.DataFrame(m_rows)
            render_chart(m_df, "Month", "Total", "yr_chart", "Vertical Bars")
            disp_m = m_df.copy()
            disp_m["Total"] = disp_m["Total"].map(fmt_n)
            st.dataframe(style_shaded_totals_df(disp_m, ["Qty", "Total"], "Month", ["Total"]), use_container_width=True, hide_index=True)

            ec1, ec2, ec3 = st.columns([2, 1, 1])
            sel_m_name = ec1.selectbox("Month categories", [m[1] for m in months_order], index=today.month - 1)
            if ec2.button("Expand All"):
                st.session_state["exp_all"] = True
            if ec3.button("Collapse All"):
                st.session_state["exp_all"] = False
            exp_all = bool(st.session_state.get("exp_all", False))
            sel_m_num = {v: k for k, v in months_order}[sel_m_name]
            sub_m = y_df[y_df["month_num"] == sel_m_num]
            for cat in sorted(sub_m["cat"].unique().tolist()):
                c_df = sub_m[sub_m["cat"] == cat].sort_values(["dt", "name"])
                with st.expander(f"{cat} — {fmt_n(c_df['tot_num'].sum())} ({len(c_df)})", expanded=exp_all):
                    tbl = pd.DataFrame({
                        "Date": c_df["date"],
                        "Item Name": c_df["name"],
                        "Qty": c_df["qty_num"],
                        "Store": c_df["store"],
                        "Unit Price": c_df["unit_num"].map(fmt_n),
                        "Discount": c_df["disc_num"].map(fmt_n),
                        "Total": c_df["tot_num"].map(fmt_n),
                        "Notes": c_df["notes_clean"],
                    })
                    st.dataframe(style_shaded_totals_df(tbl, ["Qty", "Unit Price", "Discount", "Total"], "Date", ["Unit Price", "Discount", "Total"]), use_container_width=True, hide_index=True)

        elif mode == "Week (Mon–Sun)":
            picked = st.date_input("Pick any date in the week", value=current_monday)
            wk_start = picked - timedelta(days=picked.weekday())
            st.caption(f"Week **{wk_start.strftime('%Y-W%V')}** ({wk_start.isoformat()} to {(wk_start + timedelta(days=6)).isoformat()})")
            rows = []
            for off in range(7):
                d_obj = wk_start + timedelta(days=off)
                sub = df[df["dt"].dt.date == d_obj]
                rows.append({"Day": f"{d_obj.strftime('%a')} ({d_obj.isoformat()})", "Qty": round(float(sub["qty_num"].sum()), 2) if not sub.empty else 0.0, "Total": float(sub["tot_num"].sum()) if not sub.empty else 0.0})
            wk_df = pd.DataFrame(rows)
            render_pinned_totals([("Week Total", fmt_n(wk_df["Total"].sum())), ("Qty", f"{wk_df['Qty'].sum():,.2f}")])
            render_chart(wk_df, "Day", "Total", "wk_chart", "Vertical Bars")
            disp_wk = wk_df.copy()
            disp_wk["Total"] = disp_wk["Total"].map(fmt_n)
            st.dataframe(style_shaded_totals_df(disp_wk, ["Qty", "Total"], "Day", ["Total"]), use_container_width=True, hide_index=True)

        else:
            sel_day = st.date_input("Select Day", value=today)
            d_df = df[df["dt"].dt.date == sel_day].sort_values(["dt", "name"])
            render_pinned_totals([(f"{sel_day.isoformat()} Total", fmt_n(d_df["tot_num"].sum())), ("Qty", f"{d_df['qty_num'].sum():,.2f}")])
            if d_df.empty:
                st.info(f"No purchases on {sel_day.isoformat()} — N$ 0.00.")
            else:
                tbl = pd.DataFrame({
                    "Date": d_df["date"],
                    "Item Name": d_df["name"],
                    "Qty": d_df["qty_num"],
                    "Store": d_df["store"],
                    "Unit Price": d_df["unit_num"].map(fmt_n),
                    "Discount": d_df["disc_num"].map(fmt_n),
                    "Total": d_df["tot_num"].map(fmt_n),
                    "Notes": d_df["notes_clean"],
                })
                st.dataframe(style_shaded_totals_df(tbl, ["Qty", "Unit Price", "Discount", "Total"], "Date", ["Unit Price", "Discount", "Total"]), use_container_width=True, hide_index=True)

# ---------------- YEARLY BUDGETS ----------------
elif active_tab == "years":
    st.subheader("📆 Yearly Budgets & Multi-Year Spend List")
    bf_df = cached_load("Budget_Feed")
    b_df = cached_load("Budgets")
    if bf_df.empty:
        st.info("No budget feed records yet.")
    else:
        bf = bf_df.copy()
        bf["amt_num"] = clean_num(bf["amount"])
        bf["yr"] = pd.to_datetime(bf["date"], errors="coerce").dt.year.fillna(date.today().year).astype(int)
        yr_totals = bf.groupby("yr", as_index=False)["amt_num"].sum().sort_values("yr")
        total_yearly_budget = float(clean_num(b_df["yearly_limit"]).sum()) if (not b_df.empty and "yearly_limit" in b_df.columns) else float(clean_num(b_df.get("monthly_limit", pd.Series([0]))).sum() * 12)

        render_pinned_totals([("All Years Spend", fmt_n(yr_totals["amt_num"].sum())), ("Annual Budget Cap", fmt_n(total_yearly_budget))])
        render_chart(yr_totals, "yr", "amt_num", "multi_yr_chart", "Vertical Bars")

        rows = []
        for _, r in yr_totals.iterrows():
            y = int(r["yr"])
            spent = float(r["amt_num"])
            var = total_yearly_budget - spent
            rows.append({
                "Year": str(y),
                "Budget Cap": fmt_n(total_yearly_budget),
                "Actual Spend": fmt_n(spent),
                "Variance": fmt_n(var),
                "Notes": "Current year" if y == date.today().year else "",
            })
        st.dataframe(style_shaded_totals_df(pd.DataFrame(rows), ["Budget Cap", "Actual Spend", "Variance"], "Year", ["Budget Cap", "Actual Spend", "Variance"]), use_container_width=True, hide_index=True)

# ---------------- STORES & SPEND ----------------
elif active_tab == "stores":
    st.subheader("🏪 Stores & Spending (Merged Across Branches)")
    rec_df = cached_load("Receipts")
    if rec_df.empty:
        st.info("No receipts yet.")
    else:
        r = rec_df.copy()
        r["store_group"] = r["store"].map(normalise_store_name)
        r["grand_num"] = clean_num(r.get("grand_total", pd.Series([0] * len(r))))
        summary = (
            r.groupby("store_group", as_index=False)
            .agg(visits=("receipt_id", "count"), spent_num=("grand_num", "sum"), towns=("city_town", lambda s: ", ".join(sorted({x for x in s.dropna().astype(str) if x.strip()}))))
            .sort_values("spent_num", ascending=False)
        )
        summary["Total Spent"] = summary["spent_num"].map(fmt_n)
        render_pinned_totals([("Unique Stores", f"{len(summary)}"), ("Total Spend", fmt_n(summary["spent_num"].sum()))])
        render_chart(summary, "store_group", "spent_num", "store_chart", "Vertical Bars")
        st.dataframe(
            style_shaded_totals_df(summary[["store_group", "visits", "towns", "Total Spent"]], ["visits", "Total Spent"], "store_group", ["Total Spent"]),
            use_container_width=True,
            hide_index=True,
        )

# ---------------- ITEMS DATABASE ----------------
elif active_tab == "items":
    st.subheader("📦 Items Database")
    items_df = cached_load("Line_Items")
    if items_df.empty:
        st.info("No items yet.")
    else:
        df = items_df.copy()
        df["sheet_row"] = df.index + 2
        df["qty_num"] = clean_num(df.get("quantity", pd.Series([0] * len(df))))
        df["unit_num"] = clean_num(df.get("unit_price", pd.Series([0] * len(df))))
        df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
        df["name"] = df.get("standard_name", df.get("raw_item_name", "")).astype(str).str.strip()
        df["notes_clean"] = df.get("notes", "").fillna("").astype(str)

        filtered = sort_and_filter_table(df, "items_db", "chronological")
        disp = pd.DataFrame({
            "Date": filtered["date"],
            "Item Name": filtered["name"],
            "Qty": filtered["qty_num"],
            "Store": filtered["store"],
            "Unit Price": filtered["unit_num"].map(fmt_n),
            "Total": filtered["tot_num"].map(fmt_n),
            "Notes": filtered["notes_clean"],
            "Created": filtered.get("created_at", ""),
        })
        render_pinned_totals([("Rows", f"{len(disp)}"), ("Qty", f"{filtered['qty_num'].sum():,.2f}"), ("Total", fmt_n(filtered["tot_num"].sum()))])
        st.dataframe(style_shaded_totals_df(disp, ["Qty", "Total"], "Date", ["Total"]), use_container_width=True, hide_index=True)

        st.markdown("### ✏️ Quick Note on Any Item")
        labels = [f"Row {int(r['sheet_row'])}: {r['date']} | {r['name']} | {r['store']}" for _, r in df.iterrows()]
        sel_lbl = st.selectbox("Item", labels)
        row_num = int(df.iloc[labels.index(sel_lbl)]["sheet_row"])
        note_txt = st.text_input("Note", value=str(df.iloc[labels.index(sel_lbl)]["notes_clean"]))
        if st.button("Save Item Note"):
            update_line_item_field(SHEET_ID, GCP_SERVICE_ACCOUNT, row_num, "notes", note_txt)
            clear_all_caches()
            st.success("Note saved.")
            st.rerun()

# ---------------- PRICE HISTORY ----------------
elif active_tab == "price":
    st.subheader("📈 Price History")
    ph_df = cached_load("Price_History")
    if ph_df.empty:
        st.info("No price changes recorded yet.")
    else:
        shown = sort_and_filter_table(ph_df, "price_hist", "chronological")
        render_pinned_totals([("Changes", f"{len(shown)}")])
        st.dataframe(style_shaded_totals_df(shown, [], "standard_name", []), use_container_width=True, hide_index=True)

# ---------------- CUSTOM LISTS ----------------
elif active_tab == "lists":
    st.subheader("🗂️ Custom Lists")
    items_df = cached_load("Line_Items")
    if not items_df.empty:
        df = items_df.copy()
        df["sheet_row"] = df.index + 2
        df["tot_num"] = clean_num(df.get("total_price", pd.Series([0] * len(df))))
        df["list_name"] = df.get("list_name", "Unassigned").replace("", "Unassigned").fillna("Unassigned")
        roll = df.groupby("list_name", as_index=False).agg(items=("tot_num", "count"), spent_num=("tot_num", "sum")).sort_values("list_name")
        roll["Total"] = roll["spent_num"].map(fmt_n)
        render_pinned_totals([("Lists Total", fmt_n(df["tot_num"].sum()))])
        st.dataframe(style_shaded_totals_df(roll[["list_name", "items", "Total"]], ["items", "Total"], "list_name", ["Total"]), use_container_width=True, hide_index=True)

        labels = [f"Row {int(r['sheet_row'])}: {r['date']} | {r.get('standard_name','')} [{r['list_name']}]" for _, r in df.iterrows()]
        sel = st.selectbox("Move item", labels)
        new_l = st.selectbox("Target list", list_options)
        if st.button("Move Item"):
            update_line_item_list(SHEET_ID, GCP_SERVICE_ACCOUNT, int(df.iloc[labels.index(sel)]["sheet_row"]), new_l)
            clear_all_caches()
            st.rerun()

# ---------------- DATABASE & DELETE ----------------
elif active_tab == "db":
    st.subheader("🗄️ Database, Notes & Delete")
    tname = st.radio("Tab", ["Receipts", "Line_Items", "Budget_Feed", "Lists", "Budgets", "Price_History"], horizontal=True)
    raw = cached_load(tname)
    if raw.empty:
        st.info("Empty tab.")
    else:
        shown = sort_and_filter_table(raw, f"db_{tname}", "chronological")
        if tname == "Receipts":
            if "phone" in shown.columns:
                shown["phone"] = shown["phone"].map(clean_phone_display)
            disp = style_shaded_totals_df(shown, ["subtotal", "discount_total", "vat_amount", "grand_total"], "receipt_id", ["subtotal", "discount_total", "vat_amount", "grand_total"])
        elif tname == "Line_Items":
            disp = style_shaded_totals_df(shown, ["quantity", "unit_price", "discount", "total_price"], "receipt_id", ["unit_price", "discount", "total_price"])
        elif tname == "Budget_Feed":
            disp = style_shaded_totals_df(shown, ["amount"], "date", ["amount"])
        elif tname == "Budgets":
            disp = style_shaded_totals_df(shown, ["monthly_limit"], "category", ["monthly_limit"])
        elif tname == "Lists":
            disp = style_shaded_totals_df(shown, ["target_budget"], "list_name", ["target_budget"])
        else:
            disp = style_shaded_totals_df(shown, [], "standard_name", [])
        st.dataframe(disp, use_container_width=True, hide_index=True)

        if tname == "Receipts":
            st.divider()
            rec_labels = [f"{r.get('receipt_id','')} | {r.get('date','')} | {r.get('store','')}" for _, r in raw.iterrows()]
            sel_r = st.selectbox("Edit receipt metadata / notes", rec_labels)
            rec = raw.iloc[rec_labels.index(sel_r)]
            new_country = dropdown_with_other("Country", str(rec.get("country", "Namibia")), COUNTRY_OPTIONS, "db_c")
            new_notes = st.text_input("Notes", value=str(rec.get("notes", "")))
            if st.button("Save Receipt Fix"):
                update_receipt_metadata(SHEET_ID, GCP_SERVICE_ACCOUNT, str(rec.get("receipt_id", "")), {"country": new_country, "notes": new_notes})
                clear_all_caches()
                st.rerun()

            dups = find_duplicate_receipts(raw)
            if not dups.empty:
                st.warning(f"{len(dups)} duplicate rows found.")
            if st.button("Delete Selected Receipt Everywhere"):
                delete_receipt_everywhere(
                    SHEET_ID,
                    GCP_SERVICE_ACCOUNT,
                    str(rec.get("receipt_id", "")),
                    str(rec.get("store", "")),
                    str(rec.get("date", "")),
                    float(clean_num(pd.Series([rec.get("grand_total", 0)])).iloc[0]),
                )
                clear_all_caches()
                st.rerun()

# ---------------- SMART SHOPPING LIST ----------------
elif active_tab == "shopping":
    st.subheader("🛒 Smart Shopping List")
    items_df = cached_load("Line_Items")
    if items_df.empty:
        st.info("No items yet.")
    else:
        df = items_df.copy()
        df["unit_num"] = clean_num(df["unit_price"])
        df["name"] = df.get("standard_name", df.get("raw_item_name", "")).astype(str).str.strip()
        df = df[df["unit_num"] > 0]
        counts = df.groupby("name")["store"].nunique().to_dict()
        best = df.sort_values("unit_num").groupby("name", as_index=False).first()[["name", "store", "pack_size", "unit_num"]]
        best["shops_compared"] = best["name"].map(counts)
        best["Unit Price"] = best["unit_num"].map(fmt_n)
        best["Notes"] = ""
        view = best[["name", "store", "pack_size", "shops_compared", "Unit Price", "Notes"]].sort_values("name")

        def _hl(row):
            return ["color: #16a34a; font-weight: 700;"] * len(row) if int(row["shops_compared"]) > 1 else [""] * len(row)

        render_pinned_totals([("Estimated Total", fmt_n(best["unit_num"].sum()))])
        st.dataframe(view.style.apply(_hl, axis=1), use_container_width=True, hide_index=True)

# ---------------- BUDGETS ----------------
elif active_tab == "budget":
    st.subheader("🎯 Budgets (Green = Within, Red = Overspent)")
    bf_df = cached_load("Budget_Feed")
    b_df = cached_load("Budgets")
    with st.form("budget_form", clear_on_submit=True):
        c1, c2, c3, c4 = st.columns(4)
        cat = c1.text_input("Category")
        m_lim = c2.number_input("Monthly (N$)", min_value=0.0, step=100.0)
        y_lim = c3.number_input("Yearly (N$)", min_value=0.0, step=500.0)
        note = c4.text_input("Notes")
        if st.form_submit_button("Save Budget") and cat.strip():
            upsert_budget_limit(SHEET_ID, GCP_SERVICE_ACCOUNT, cat.strip(), m_lim, "NAD", note, y_lim or m_lim * 12)
            clear_all_caches()
            st.rerun()

    if not bf_df.empty:
        bf = bf_df.copy()
        bf["amt_num"] = clean_num(bf["amount"])
        bf["month"] = pd.to_datetime(bf["date"], errors="coerce").dt.to_period("M").astype(str)
        sel_m = st.selectbox("Month", sorted(bf["month"].dropna().unique().tolist(), reverse=True))
        spent_map = bf[bf["month"] == sel_m].groupby("category")["amt_num"].sum().to_dict()
        for cat_name in sorted(set(budget_cats) | set(spent_map.keys())):
            lim = 0.0
            if not b_df.empty and "category" in b_df.columns:
                m = b_df[b_df["category"].astype(str).str.lower() == cat_name.lower()]
                if not m.empty:
                    lim = float(clean_num(m["monthly_limit"]).iloc[0])
            act = float(spent_map.get(cat_name, 0.0))
            over = lim > 0 and act > lim
            pct = min((act / lim) * 100.0, 100.0) if lim > 0 else (100.0 if act > 0 else 0.0)
            st.markdown(f"**{cat_name}** — {'🔴 Overspent' if over else '🟢 Within'} | {fmt_n(act)} / {fmt_n(lim)}")
            st.markdown(f'<div class="budget-track"><div class="{"budget-fill-over" if over else "budget-fill-ok"}" style="width:{pct:.1f}%"></div></div>', unsafe_allow_html=True)
