"""Receipt fields and upload validation shared by the app and database."""

from dataclasses import dataclass
from datetime import date
from io import BytesIO

from PIL import Image

from budget.importer import amount_to_cents


MAX_IMAGE_BYTES = 10_000_000
MAX_IMAGE_PIXELS = 25_000_000


@dataclass(frozen=True)
class ReceiptFields:
    merchant: str
    purchase_date: date
    total_cents: int

    def __post_init__(self) -> None:
        if not self.merchant.strip():
            raise ValueError("Enter the receipt merchant.")
        if type(self.purchase_date) is not date:
            raise ValueError("Enter the purchase date.")
        if type(self.total_cents) is not int or not 0 < self.total_cents <= 2**63:
            raise ValueError("Enter a positive receipt total in USD.")

    @classmethod
    def from_inputs(cls, merchant: str, purchase_date: date, total_usd: str) -> "ReceiptFields":
        # Parse with the expense sign so the full SQLite expense range is valid.
        total_cents = -amount_to_cents(total_usd.strip(), reverse_sign=True)
        return cls(merchant.strip(), purchase_date, total_cents)

    def match_dates(self) -> tuple[str, str]:
        """Inclusive date bounds for a transaction posted within three days."""
        ordinal = self.purchase_date.toordinal()
        first = date.fromordinal(max(date.min.toordinal(), ordinal - 3))
        last = date.fromordinal(min(date.max.toordinal(), ordinal + 3))
        return first.isoformat(), last.isoformat()


@dataclass(frozen=True)
class ReceiptAttachment:
    image_hash: str
    merchant: str
    purchase_date: str
    image: bytes


def validate_receipt_image(data: bytes) -> None:
    """Check the actual image format and decode it within a reasonable size."""
    if not isinstance(data, bytes) or not data:
        raise ValueError("Upload a JPG or PNG receipt image.")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Receipt images can be up to 10 MB.")
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG"]) as photo:
            if photo.width * photo.height > MAX_IMAGE_PIXELS:
                raise ValueError("Receipt images can be up to 25 megapixels.")
            if getattr(photo, "is_animated", False):
                raise ValueError("Upload a single still image for the receipt.")
            photo.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ValueError("Receipt images can be up to 25 megapixels.") from error
    except (OSError, SyntaxError) as error:
        raise ValueError("Upload a valid JPG or PNG receipt image.") from error
