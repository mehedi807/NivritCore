"""Analyze and edit the sample files in a later run."""

import subprocess
from pathlib import Path

from docx import Document
from openpyxl import load_workbook
from PIL import Image, ImageDraw
from pptx import Presentation
from pypdf import PdfReader, PdfWriter


def main() -> None:
    assert Path("sample.txt").read_text() == "Initial text\n"
    Path("sample.txt").write_text("Edited text\n")
    assert Path("sample.py").read_text() == "print(42)\n"
    Path("sample.py").write_text("print(43)\n")

    document = Document("sample.docx")
    assert document.paragraphs[0].text == "Initial document"
    document.paragraphs[0].text = "Edited document"
    document.save("sample.docx")
    sheet = load_workbook("sample.xlsx")
    assert sheet.active["A1"].value == 42
    sheet.active["A1"] = 43
    sheet.save("sample.xlsx")
    slides = Presentation("sample.pptx")
    assert slides.slides[0].shapes.title.text == "Initial slide"
    slides.slides[0].shapes.title.text = "Edited slide"
    slides.save("sample.pptx")

    pages = PdfReader("sample.pdf").pages
    assert len(pages) == 4
    writer = PdfWriter()
    writer.add_page(pages[0])
    writer.write("sample.pdf")
    with Image.open("sample.png") as image:
        assert image.size == (1920, 1080)
        ImageDraw.Draw(image).rectangle((0, 0, 50, 50), fill="red")
        image.save("sample.png")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", "sample.mp4", "-t", "1",
         "-c", "copy", "edited.mp4"],
        check=True, stdin=subprocess.DEVNULL,
    )
    Path("edited.mp4").replace("sample.mp4")


if __name__ == "__main__":
    main()
