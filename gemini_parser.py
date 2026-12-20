import io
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

class ReceiptLineItem(BaseModel):
    raw_item_name: str = Field(description="Exact item text printed on the receipt")
    standard_name: str = Field(description="Clean normalised product name with size/unit, e.g. Full Cream Milk 2L")
    brand: str = Field(default="Unknown", description="Brand name if identifiable, else Unknown")
    item_category: str = Field(description="Sub-category, e.g. Dairy, Produce, Bakery, Cleaning, Fuel")
    quantity: float = Field(default=1.0)
    unit_price: float = Field(default=0.0)
    discount: float = Field(default=0.0)
    total_price: float = Field(default=0.0)

class ParsedReceipt(BaseModel):
    date: str = Field(description="YYYY-MM-DD if visible, else empty string")
    time: str = Field(description="HH:MM if visible, else empty string")
    store: str = Field(description="Merchant or shop name")
    payment_method: str = Field(default="Unknown")
    receipt_category: ReceiptCategory = Field(default="Other")
    subtotal: float = Field(default=0.0)
    discount_total: float = Field(default=0.0)
    vat_amount: float = Field(default=0.0)
    grand_total: float = Field(default=0.0)
    currency: str = Field(default="NAD")
    items: list[ReceiptLineItem] = Field(default_factory=list)

def parse_receipt_image(image_bytes: bytes, api_key: str) -> ParsedReceipt:
    client = genai.Client(api_key=api_key)
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")

    prompt = (
        "Extract every field and line item from this receipt accurately. "
        "Normalise product names into standard_name so identical products from different "
        "shops match over time. Include discounts per line item if shown. "
        "Use British/Cambridge spelling in text descriptions."
    )

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[img, prompt],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ParsedReceipt,
            temperature=0.1,
        ),
    )

    if response.parsed is None:
        raise ValueError("Gemini could not parse the receipt into structured JSON.")
    return response.parsed
