"""Fixed document and multilingual rendering workload for the sandbox image."""

import json
import subprocess
import tempfile
import time
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageChops, ImageStat
from pptx import Presentation
from pypdf import PdfWriter

SAMPLES = (
    ("en", "Noto Sans", "Hello"),
    ("bn", "Noto Sans Bengali", "ক্ষি"),
    ("hi", "Noto Sans Devanagari", "क्षि"),
    ("ar", "Noto Sans Arabic", "سلام"),
)
WIDTH = 1920
HEIGHT = 1080
DURATION_SECONDS = 30
FPS = 30
LIMIT_SECONDS = 300
CHECK_SECONDS = (0, 15, 29)


def command(*args: str) -> None:
    subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def pango(language, font, text, output, layout=None):
    args = ["pango-view", "--no-display", "--dpi=72", "--margin=18", f"--language={language}",
            f"--font={font} 32", f"--text={text}", f"--output={output}"]
    if language == "ar":
        args.append("--rtl")
    if layout is not None:
        args.append(f"--serialize-to={layout}")
    command(*args)


def render(root: Path) -> float:
    canvas = Image.new("RGB", (WIDTH, HEIGHT), "white")
    top = (HEIGHT - len(SAMPLES) * 160) // 2
    writer = PdfWriter()
    for index, (language, font, phrase) in enumerate(SAMPLES):
        png = root / f"{language}.png"
        pdf = root / f"{language}.pdf"
        layout = root / f"{language}.json"
        reference = root / f"{language}-pdf"
        pango(language, font, phrase, png, layout)
        data = json.loads(layout.read_text())["output"]
        assert data["unknown-glyphs"] == 0
        line = data["lines"][0]
        glyphs = line["runs"][0]["glyphs"]
        if language in ("bn", "hi"):
            assert len(glyphs) < len(phrase)
        if language == "ar":
            assert line["direction"] == "rtl"
            clusters = [glyph["log-cluster"] for glyph in glyphs]
            assert clusters == sorted(clusters, reverse=True)
            for isolated in phrase:
                pango(language, font, isolated, root / "isolated.png", root / "isolated.json")
                item = json.loads((root / "isolated.json").read_text())
                isolated_id = item["output"]["lines"][0]["runs"][0]["glyphs"][0]["glyph"]
                if isolated_id not in {glyph["glyph"] for glyph in glyphs}:
                    break
            else:
                raise AssertionError("Arabic glyphs did not change with joining")
        pango(language, font, phrase, pdf)
        command("pdftoppm", "-r", "72", "-png", "-singlefile", str(pdf), str(reference))
        with Image.open(png) as source, Image.open(reference.with_suffix(".png")) as raster:
            source_rgb = source.convert("RGB")
            raster_rgb = raster.convert("RGB")
            assert max(abs(a - b) for a, b in zip(source_rgb.size, raster_rgb.size)) <= 1
            assert max(ImageStat.Stat(ImageChops.difference(source_rgb, raster_rgb.resize(source_rgb.size))).mean) < 24
            canvas.paste(source_rgb, ((WIDTH - source_rgb.width) // 2, top + index * 160))
        writer.append(pdf)

    writer.write("sample.pdf")
    canvas.save("sample.png")
    started = time.monotonic()
    command(
        "ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", "sample.png",
        "-t", str(DURATION_SECONDS), "-r", str(FPS), "-c:v", "libx264",
        "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "sample.mp4",
    )
    elapsed = time.monotonic() - started
    for second in CHECK_SECONDS:
        frame = root / f"video-frame-{second}.png"
        command(
            "ffmpeg", "-v", "error", "-ss", str(second), "-i", "sample.mp4",
            "-frames:v", "1", "-threads", "1", str(frame),
        )
        with Image.open(frame) as decoded:
            frame_rgb = decoded.convert("RGB")
            assert frame_rgb.size == canvas.size
            difference = ImageStat.Stat(ImageChops.difference(canvas, frame_rgb)).mean
            assert max(difference) < 5, (
                f"Video frame at {second}s differs from the reference canvas: {difference}"
            )
    return elapsed


def main() -> None:
    started = time.monotonic()
    Path("sample.txt").write_text("Initial text\n")
    Path("sample.py").write_text("print(42)\n")
    with tempfile.TemporaryDirectory() as root:
        elapsed = render(Path(root))
    document = Document()
    document.add_paragraph("Initial document")
    document.save("sample.docx")
    sheet = Workbook()
    sheet.active["A1"] = 42
    sheet.save("sample.xlsx")
    slides = Presentation()
    slides.slides.add_slide(slides.slide_layouts[0]).shapes.title.text = "Initial slide"
    slides.save("sample.pptx")
    total = time.monotonic() - started
    print(json.dumps({
        "video_seconds": round(elapsed, 3),
        "total_seconds": round(total, 3),
        "width": WIDTH,
        "height": HEIGHT,
        "duration_s": DURATION_SECONDS,
        "fps": FPS,
    }))
    assert total <= LIMIT_SECONDS, (
        f"Video workload took {total:.1f} seconds, over the {LIMIT_SECONDS}-second limit"
    )


if __name__ == "__main__":
    main()
