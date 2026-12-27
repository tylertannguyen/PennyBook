from datetime import date
from io import BytesIO
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest
from PIL import Image

from budget.receipt_ocr import OCR_TIMEOUT_SECONDS, ReceiptOCRError, extract_receipt_text
from budget.receipt_text import parse_receipt_text
from budget.receipts import validate_receipt_image


@pytest.fixture
def receipt_png():
    return (Path(__file__).resolve().parents[1] / "sample_data" / "market_receipt.png").read_bytes()


def test_ocr_passes_prepared_image_to_local_tesseract_with_a_timeout(monkeypatch, receipt_png):
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=b"Market\nTOTAL $9.99\n"))
    monkeypatch.setattr("budget.receipt_ocr.subprocess.run", runner)

    assert extract_receipt_text(receipt_png) == "Market\nTOTAL $9.99"
    args, options = runner.call_args
    assert args[0][:3] == ["tesseract", "stdin", "stdout"]
    assert args[0][-2:] == ["--psm", "4"]
    with Image.open(BytesIO(options["input"])) as prepared:
        assert prepared.format == "PNG"
        assert prepared.mode == "L"
        assert prepared.size == (1240, 1440)
    assert options["timeout"] == OCR_TIMEOUT_SECONDS
    assert not options.get("shell", False)


@pytest.mark.parametrize(
    "failure, message",
    [
        (FileNotFoundError(), "Tesseract was not found"),
        (subprocess.TimeoutExpired("tesseract", OCR_TIMEOUT_SECONDS), "timed out"),
        (subprocess.CalledProcessError(1, "tesseract"), "could not read"),
        (PermissionError(), "could not read"),
    ],
)
def test_ocr_errors_are_friendly_without_tesseract(monkeypatch, receipt_png, failure, message):
    monkeypatch.setattr("budget.receipt_ocr.subprocess.run", Mock(side_effect=failure))
    with pytest.raises(ReceiptOCRError, match=message):
        extract_receipt_text(receipt_png)


def test_empty_ocr_output_reports_no_text(monkeypatch, receipt_png):
    monkeypatch.setattr(
        "budget.receipt_ocr.subprocess.run", Mock(return_value=subprocess.CompletedProcess([], 0, stdout=b"\n\n")),
    )
    with pytest.raises(ReceiptOCRError, match="did not find any text"):
        extract_receipt_text(receipt_png)


def test_local_grocery_template_image_to_fields():
    path = os.environ.get("PENNYBOOK_OCR_GROCERY_IMAGE")
    if not path:
        pytest.skip("Set PENNYBOOK_OCR_GROCERY_IMAGE to a local copy of the public grocery template.")

    image = Path(path).read_bytes()
    validate_receipt_image(image)
    parsed = parse_receipt_text(extract_receipt_text(image))
    assert (parsed.merchant or "").casefold() in {"walmart", "wall-mart-superstore"}
    assert parsed.purchase_date == date(2020, 10, 17)
    assert parsed.total_cents == 2727
