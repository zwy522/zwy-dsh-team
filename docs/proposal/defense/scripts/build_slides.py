#!/usr/bin/env python3
"""Render the proposal-defense outline (YAML) into a 16:9 PowerPoint deck.

Usage:
    python3 scripts/build_slides.py slides/2026-12-24/outline.yml

Outline schema (all keys optional except title):
    title:      deck title (str; "\n" starts a second line on the cover)
    subtitle:   deck subtitle (str)
    scene:      cover scene / affiliation line (str)
    date:       YYYY-MM-DD (str)
    author:     presenter (str)
    meta:       cover metadata override (str)
    end_title / end_subtitle / end_meta: closing slide text
    show_toc:   bool; with "toc: [[title, note], ...]" to set sections manually
    slides:     list of slide dicts:
        title:    slide title (str)
        bullets:  list[str]
        image:    path relative to this folder, or to the outline file
        table:    {columns, rows, col_widths, header_size, body_size, row_height}
        notes:    speaker notes (str)
        font_size: optional bullet size override (pt)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.util import Emu, Inches, Pt

FONT = "Microsoft YaHei"
DARK = RGBColor(0x1F, 0x3A, 0x5F)
GREY = RGBColor(0x5A, 0x5A, 0x5A)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
SLIDE_W, SLIDE_H = Inches(13.333), Inches(7.5)
MARGIN_X = Inches(0.75)


def add_textbox(slide, left, top, width, height, text, size, color, bold=False, align=PP_ALIGN.LEFT):
    box = slide.shapes.add_textbox(left, top, width, height)
    frame = box.text_frame
    frame.word_wrap = True
    para = frame.paragraphs[0]
    para.alignment = align
    run = para.add_run()
    run.text = text
    run.font.name = FONT
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    return box


def add_rect(slide, left, top, width, height, color):
    from pptx.enum.shapes import MSO_SHAPE

    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, width, height)
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    shape.line.fill.background()
    return shape


def title_slide(prs, data, accent):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_rect(slide, 0, 0, SLIDE_W, SLIDE_H, DARK)
    add_rect(slide, 0, Inches(5.15), SLIDE_W, Inches(0.06), accent)
    add_textbox(slide, MARGIN_X, Inches(2.0), Inches(11.8), Inches(1.6), data.get("title", ""), 40, WHITE, bold=True)
    subtitle = data.get("subtitle")
    if subtitle:
        add_textbox(slide, MARGIN_X, Inches(3.45), Inches(11.8), Inches(0.8), subtitle, 22, RGBColor(0xD9, 0xE2, 0xEC))
    meta = "    ".join(x for x in (data.get("author"), data.get("date")) if x)
    if meta:
        add_textbox(slide, MARGIN_X, Inches(5.5), Inches(11.8), Inches(0.6), meta, 16, RGBColor(0xC9, 0xD6, 0xE2))
    return slide


def content_slide(prs, spec, accent, footer, page, outline_dir: Path):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    add_textbox(slide, MARGIN_X, Inches(0.38), Inches(11.8), Inches(0.8), spec.get("title", ""), 28, DARK, bold=True)
    add_rect(slide, MARGIN_X, Inches(1.18), Inches(1.1), Inches(0.05), accent)
    if footer:
        add_textbox(slide, MARGIN_X, Inches(6.95), Inches(9.0), Inches(0.4), footer, 11, GREY)
    add_textbox(slide, Inches(11.9), Inches(6.95), Inches(0.9), Inches(0.4), str(page), 11, GREY, align=PP_ALIGN.RIGHT)

    bullets = spec.get("bullets") or []
    table_spec = spec.get("table")
    image_path = resolve_image(spec.get("image"), outline_dir)

    body_top = Inches(1.45)
    body_h = Inches(5.3)

    if image_path and table_spec:
        text_w = Inches(5.6)
        media_left = Inches(6.6)
        media_w = Inches(5.9)
    elif image_path or table_spec:
        text_w = Inches(11.8) if not bullets else Inches(5.6)
        media_left = Inches(6.6) if bullets else MARGIN_X
        media_w = Inches(5.9) if bullets else Inches(11.8)
    else:
        text_w, media_left, media_w = Inches(11.8), None, None

    if bullets:
        box = slide.shapes.add_textbox(MARGIN_X, body_top, text_w, body_h)
        frame = box.text_frame
        frame.word_wrap = True
        for i, item in enumerate(bullets[:6]):
            para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
            para.space_after = Pt(10)
            run = para.add_run()
            run.text = f"•  {item}"
            run.font.name = FONT
            run.font.size = Pt(19)
            run.font.color.rgb = RGBColor(0x26, 0x26, 0x26)

    if image_path and media_left is not None:
        top = body_top
        max_w, max_h = media_w, body_h
        try:
            with Image.open(image_path) as im:
                w, h = im.size
        except Exception as exc:  # pragma: no cover - reporting only
            print(f"warn: cannot read image {image_path}: {exc}", file=sys.stderr)
            w, h = 16, 9
        # fit inside the media box while preserving aspect ratio
        ratio = min(int(max_w) / w, int(max_h) / h)
        pic_w, pic_h = int(w * ratio), int(h * ratio)
        left = int(media_left) + (int(media_w) - pic_w) // 2
        new_top = int(top) + (int(max_h) - pic_h) // 2
        slide.shapes.add_picture(str(image_path), Emu(left), Emu(new_top), width=Emu(pic_w), height=Emu(pic_h))

    if table_spec and media_left is not None:
        columns = [str(c) for c in table_spec.get("columns", [])]
        rows = [[str(c) for c in row] for row in table_spec.get("rows", [])]
        if columns:
            shape = slide.shapes.add_table(len(rows) + 1, len(columns), media_left, body_top, media_w, Inches(0.5) * (len(rows) + 1))
            table = shape.table
            for col, name in enumerate(columns):
                cell = table.cell(0, col)
                cell.text = name
                for para in cell.text_frame.paragraphs:
                    for run in para.runs:
                        run.font.name = FONT
                        run.font.size = Pt(13)
                        run.font.bold = True
            for r, row in enumerate(rows, start=1):
                for c, value in enumerate(row[: len(columns)]):
                    cell = table.cell(r, c)
                    cell.text = value
                    for para in cell.text_frame.paragraphs:
                        for run in para.runs:
                            run.font.name = FONT
                            run.font.size = Pt(12)

    notes = spec.get("notes")
    if notes:
        slide.notes_slide.notes_text_frame.text = notes
    return slide


def resolve_image(value, outline_dir: Path):
    if not value:
        return None
    candidates = [outline_dir / value, Path.cwd() / value]
    for path in candidates:
        if path.is_file():
            return path
    # fall back to repo-root lookup: outline lives in slides/<date>/, repo root is two levels up
    root_candidate = outline_dir.parent.parent / value
    return root_candidate if root_candidate.is_file() else None


def main() -> int:
    parser = argparse.ArgumentParser(description="Render the proposal-defense outline into a .pptx deck")
    parser.add_argument("outline", help="path to outline.yml")
    parser.add_argument("--out", help="output directory (default: build/<outline parent name>)")
    parser.add_argument("--template", help="template .pptx (default: assets/template.pptx when present)")
    args = parser.parse_args()

    outline_path = Path(args.outline).resolve()
    if not outline_path.is_file():
        print(f"error: outline not found: {outline_path}", file=sys.stderr)
        return 2
    data = yaml.safe_load(outline_path.read_text(encoding="utf-8")) or {}
    out_dir = Path(args.out).resolve() if args.out else outline_path.parent.parent.parent / "build" / outline_path.parent.name
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{outline_path.parent.name}.pptx"

    repo_root = Path(__file__).resolve().parent.parent
    template = Path(args.template).resolve() if args.template else repo_root / "assets" / "template.pptx"
    if data.get("template") is not False and template.is_file():
        from template_slides import render

        count = render(template, data, outline_path.parent, out_file)
        print(f"ok: {out_file} ({count} slides, template={template.name})")
        return 0

    accent = RGBColor.from_string(str(data.get("theme", "2E86AB")).lstrip("#").upper())
    prs = Presentation()
    prs.slide_width, prs.slide_height = SLIDE_W, SLIDE_H
    title_slide(prs, data, accent)
    for page, spec in enumerate(data.get("slides") or [], start=2):
        content_slide(prs, spec, accent, data.get("footer", ""), page, outline_path.parent)

    prs.save(str(out_file))
    print(f"ok: {out_file} ({len(prs.slides)} slides)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
