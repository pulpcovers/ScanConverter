"""Build the test sample from the public-domain Galaxy Novel No. 42 scan.

archive.org only serves this file to signed-in users, so download PDF_URL
manually into test_inputs first. This script verifies the PDF checksum and
creates test_inputs\\galaxy-sample.cbz from pages 1-6 rendered as PNG files.
"""

import hashlib
import io
import sys
import zipfile
from pathlib import Path

import pypdfium2 as pdfium

ROOT = Path(__file__).resolve().parents[1]
TEST_INPUTS = ROOT / "test_inputs"
PDF_URL = ("https://archive.org/download/galaxy_novel_number_42_the_sex_war/"
           "galaxy_novel_number_42_the_sex_war.pdf")
PDF_PATH = TEST_INPUTS / "galaxy_novel_number_42_the_sex_war.pdf"
PDF_SHA256 = "cd8f4b0d632c5ae14049ff6d74a40d72c284d0ba8e932fef106d5f7768bf5f6b"
SAMPLE_PATH = TEST_INPUTS / "galaxy-sample.cbz"
PAGES = 6
SCALE = 2


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_pdf() -> None:
    if not PDF_PATH.is_file():
        raise SystemExit(f"Sign in to archive.org, download\n  {PDF_URL}\nand save it as\n  {PDF_PATH}")
    if sha256(PDF_PATH) != PDF_SHA256:
        raise SystemExit(f"{PDF_PATH.name} does not match the expected SHA-256 checksum {PDF_SHA256}.")


def build_sample() -> None:
    pdf = pdfium.PdfDocument(PDF_PATH)
    temporary = SAMPLE_PATH.with_suffix(".part")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for index in range(PAGES):
                image = pdf[index].render(scale=SCALE).to_pil().convert("RGB")
                data = io.BytesIO()
                image.save(data, format="PNG")
                archive.writestr(f"page-{index + 1:03}.png", data.getvalue())
        temporary.replace(SAMPLE_PATH)
    finally:
        pdf.close()


def main() -> int:
    check_pdf()
    build_sample()
    print(f"Created {SAMPLE_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
