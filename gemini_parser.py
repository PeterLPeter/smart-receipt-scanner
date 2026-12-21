import base64
import io
import json
from typing import Literal
from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

ReceiptCategory = Literal[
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

PurposeTag = Literal[
    "Personal",
    "Shared/Household",
    "Reimbursable/Work",
]


class ReceiptLineItem(BaseModel):
    raw_item_name: str = Field(description="Exact item text printed on the receipt")
    standard_name: str = Field(description="Clean normalised product name with size/unit, e.g. Full Cream Milk 2L")
    brand: str = Field(default="Unknown", description="Brand name if identifiable, else Unknown")
    item_category: str = Field(default="Other", description="Sub-category, e.g. Dairy, Produce, Bakery, Cleaning, Fuel")
    pack_size: str = Field(default="", description="Pack size or unit if shown, e.g. 2L, 500ml, 1kg, 105g")
    quantity: float = Field(default=1.0)
    unit_price: float = Field(default=0.0)
    discount: float = Field(default=0.0)
    total_price: float = Field(default=0.0)
    notes: str = Field(default="", description="Any extra item note or promotion detail")


class ParsedReceipt(BaseModel):
    date: str = Field(default="", description="YYYY-MM-DD if visible, else empty string")
    time: str = Field(default="", description="HH:MM if visible, else empty string")
    store: str = Field(default="", description="Merchant or shop name")
    branch_address: str = Field(default="", description="Branch name or street address")
    city_town: str = Field(default="", description="City or town")
    country: str = Field(default="Namibia", description="Country where the purchase occurred")
    phone: str = Field(default="", description="Contact telephone number if printed; return empty string if absent or unreadable, never 'Error'")
    vat_number: str = Field(default="", description="VAT or tax registration number")
    invoice_number: str = Field(default="", description="Tax invoice, receipt or transaction number")
    cashier: str = Field(default="", description="Cashier or server name")
    payment_method: str = Field(default="Card", description="Card, Visa Card, Credit Card, Cash, EFT, Electronic Payment, etc.")
    receipt_category: ReceiptCategory = Field(default="Other")
    purpose: PurposeTag = Field(default="Personal")
    subtotal: float = Field(default=0.0)
    discount_total: float = Field(default=0.0)
    vat_amount: float = Field(default=0.0)
    grand_total: float = Field(default=0.0)
    currency: str = Field(default="NAD")
    items: list[ReceiptLineItem] = Field(default_factory=list)


def _sanitise_parsed_receipt(parsed: ParsedReceipt) -> ParsedReceipt:
    phone_val = (parsed.phone or "").strip()
    if phone_val.lower() in {"error", "err", "n/a", "na", "none", "null", "unknown"}:
        parsed.phone = ""
    if not (parsed.country or "").strip():
        parsed.country = "Namibia"
    return parsed


def parse_receipt_image(image_bytes: bytes, api_key: str) -> ParsedReceipt:
    client = genai.Client(api_key=api_key)
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    b64_img = base64.b64encode(buf.getvalue()).decode("ascii")

    schema_json = json.dumps(ParsedReceipt.model_json_schema())
    prompt = (
        "Extract EVERY piece of information visible on this receipt accurately, including "
        "store name, branch/street address, city/town, country, contact phone numbers, VAT/tax "
        "number, invoice/transaction number, cashier/server name, date, time, payment method, "
        "currency, subtotal, discount total, VAT amount, grand total, and all line items. "
        "If a phone number is missing or unreadable, return an empty string ('')—NEVER return 'Error'. "
        "Do not guess country from online brand headquarters if the receipt is local; default to Namibia when unclear. "
        "Normalise product names into standard_name so identical products from different shops "
        "match over time, and extract pack_size (e.g. 500ml, 2L, 1kg) when visible. "
        "Include line-item discounts if shown. Use Cambridge English spelling in text descriptions. "
        f"Return ONLY valid JSON matching this schema: {schema_json}"
    )

    try:
        interaction = client.interactions.create(
            model="gemini-3.5-flash-lite",
            input=[
                {"type": "text", "text": prompt},
                {"type": "image", "data": b64_img, "mime_type": "image/jpeg"},
            ],
            store=False,
        )
        raw_text = getattr(interaction, "output_text", None)
        if not raw_text and getattr(interaction, "outputs", None):
            raw_text = "".join(getattr(o, "text", "") for o in interaction.outputs)
        data = json.loads(raw_text)
        return _sanitise_parsed_receipt(ParsedReceipt.model_validate(data))
    except Exception:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[img, prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ParsedReceipt,
            ),
        )
        if response.parsed is None:
            raise ValueError("Gemini could not parse the receipt into structured JSON.")
        return _sanitise_parsed_receipt(response.parsed)
