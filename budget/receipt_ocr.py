"""Read a receipt image with the optional local Tesseract executable."""

from io import BytesIO
import subprocess

from PIL import Image, ImageOps

from budget.receipts import MAX_IMAGE_PIXELS


OCR_TIMEOUT_SECONDS = 10


class ReceiptOCRError(RuntimeError):
    """A receipt could not be read by Tesseract."""


def _prepare_ocr_image(image: bytes) -> bytes:
    with Image.open(BytesIO(image), formats=["JPEG", "PNG"]) as source:
        if source.width >= 1000 or source.width * source.height > MAX_IMAGE_PIXELS // 4:
            return image

        photo = ImageOps.exif_transpose(source)
        if "A" in photo.getbands() or "transparency" in photo.info:
            rgba = photo.convert("RGBA")
            gray = Image.new("L", photo.size, "white")
            gray.paste(rgba.convert("L"), mask=rgba.getchannel("A"))
        else:
            gray = photo.convert("L")

        # Give small printed characters more pixels without changing the stored receipt.
        size = (2 * gray.width, 2 * gray.height)
        with BytesIO() as output:
            gray.resize(size, Image.Resampling.LANCZOS).save(output, format="PNG")
            return output.getvalue()


def extract_receipt_text(image: bytes) -> str:
    """Pass the uploaded image through stdin and return OCR text from stdout."""
    try:
        prepared = _prepare_ocr_image(image)
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ReceiptOCRError("Could not prepare this receipt for OCR.") from error

    try:
        # Receipts typically form one column with mixed text sizes and spacing.
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "4"],
            input=prepared, capture_output=True, check=True, timeout=OCR_TIMEOUT_SECONDS,
        )
        text = result.stdout.decode("utf-8").strip()
    except FileNotFoundError as error:
        raise ReceiptOCRError("Tesseract was not found on this computer's PATH.") from error
    except subprocess.TimeoutExpired as error:
        raise ReceiptOCRError("Receipt extraction timed out.") from error
    except (OSError, subprocess.CalledProcessError, UnicodeDecodeError) as error:
        raise ReceiptOCRError("Tesseract could not read this receipt.") from error
    if not text:
        raise ReceiptOCRError("Tesseract did not find any text.")
    return text
