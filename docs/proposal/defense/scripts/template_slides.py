#!/usr/bin/env python3
"""Render a proposal-defense outline on top of the NUDT green deck template.

The template bundled in assets/template.pptx is a trimmed 4-slide copy of the
group-meeting template (cover / TOC / content / thanks); slides other than the
content page are kept as-is and the content page is cloned per outline entry.

Template page map (1-based):
    1  cover          2  TOC            3  content page      4  thanks
"""

from __future__ import annotations

import copy
from pathlib import Path

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Emu, Inches, Pt

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

COVER, TOC, CONTENT, END = 0, 1, 2, 3  # zero-based template indices
GREEN = RGBColor(0x3F, 0x5C, 0x3F)
GREEN_LIGHT = RGBColor(0xEE, 0xF3, 0xEA)
INK = RGBColor(0x26, 0x26, 0x26)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _drop_except(prs, keep: set[int]) -> None:
    xml_slides = prs.slides._sldIdLst
    ids = list(xml_slides)
    for i in range(len(ids) - 1, -1, -1):
        if i not in keep:
            sld = ids[i]
            r_id = sld.rId
            xml_slides.remove(sld)
            prs.part.drop_rel(r_id)


def _order(prs, slides) -> None:
    xml = prs.slides._sldIdLst
    by_id = {int(sld.id): sld for sld in list(xml)}
    # Resolve ids before detaching the elements: slide.slide_id looks itself up in the list.
    wanted = [int(slide.slide_id) for slide in slides]
    for sld in list(xml):
        xml.remove(sld)
    for slide_id in wanted:
        xml.append(by_id[slide_id])


def _clone_slide(prs, src):
    new = prs.slides.add_slide(src.slide_layout)
    for shape in src.shapes:
        new.shapes._spTree.append(copy.deepcopy(shape._element))
    # remap relationship ids (pictures, links) to the new slide part
    for el in new.shapes._spTree.iter():
        for attr, value in list(el.attrib.items()):
            if not attr.startswith("{%s}" % R_NS):
                continue
            try:
                rel = src.part.rels[value]
            except KeyError:
                continue
            el.set(attr, new.part.relate_to(rel.target_part, rel.reltype))
    return new


def _font_spec(run) -> dict:
    f = run.font
    try:
        color = f.color.rgb if f.color is not None and f.color.type is not None else None
    except Exception:
        color = None
    return {"name": f.name, "size": f.size, "bold": f.bold, "italic": f.italic, "color": color}


def _apply_font(run, spec: dict) -> None:
    f = run.font
    if spec.get("name"):
        f.name = spec["name"]
    if spec.get("size"):
        f.size = spec["size"]
    if spec.get("bold") is not None:
        f.bold = spec["bold"]
    if spec.get("italic") is not None:
        f.italic = spec["italic"]
    if spec.get("color") is not None:
        f.color.rgb = spec["color"]


def _proto(slide, shape_name: str) -> dict | None:
    shape = _shape(slide, shape_name)
    if shape is None or not shape.has_text_frame:
        return None
    for para in shape.text_frame.paragraphs:
        if para.runs:
            return _font_spec(para.runs[0])
    return None


def _shape(slide, name: str):
    for shape in slide.shapes:
        if shape.name == name:
            return shape
    return None


def _set_text(shape, text: str, size=None, color=None, bold=None, align=None) -> None:
    if shape is None:
        return
    proto = None
    for para in shape.text_frame.paragraphs:
        if para.runs:
            proto = _font_spec(para.runs[0])
            break
    frame = shape.text_frame
    frame.clear()
    for i, line in enumerate(str(text).split("\n")):
        para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
        run = para.add_run()
        run.text = line
        if proto:
            _apply_font(run, proto)
        if size:
            run.font.size = Pt(size)
        if color is not None:
            run.font.color.rgb = color
        if bold is not None:
            run.font.bold = bold
        if align is not None:
            para.alignment = align


def _set_bullets(shape, bullets: list[str], size: int = 18) -> None:
    if shape is None:
        return
    frame = shape.text_frame
    proto = None
    for para in frame.paragraphs:
        if para.runs:
            proto = _font_spec(para.runs[0])
            break
    frame.clear()
    first = frame.paragraphs[0]
    # Real bullet char + hanging indent: bullet at the left edge, wrapped lines align
    # with the first-line text. Left alignment avoids stretched spaces on wrapped lines.
    indent = int(Inches(0.34))
    for i, item in enumerate(bullets):
        para = first if i == 0 else frame.add_paragraph()
        para.space_after = Pt(10)
        para.alignment = PP_ALIGN.LEFT
        pPr = para._p.get_or_add_pPr()
        pPr.set("marL", str(indent))
        pPr.set("indent", str(-indent))
        for tag in ("a:buNone", "a:buChar", "a:buAutoNum", "a:buClr", "a:buFont", "a:buSzPct", "a:buSzPts"):
            for el in pPr.findall(qn(tag)):
                pPr.remove(el)
        buClr = etree.SubElement(pPr, qn("a:buClr"))
        clr = etree.SubElement(buClr, qn("a:srgbClr"))
        clr.set("val", "262626")
        buFont = etree.SubElement(pPr, qn("a:buFont"))
        buFont.set("typeface", "Arial")
        buChar = etree.SubElement(pPr, qn("a:buChar"))
        buChar.set("char", "•")
        run = para.add_run()
        run.text = item
        if proto:
            _apply_font(run, proto)
        run.font.size = Pt(size)
        run.font.color.rgb = INK


def _move(shape, left, top, width, height) -> None:
    shape.left, shape.top = Emu(int(left)), Emu(int(top))
    shape.width, shape.height = Emu(int(width)), Emu(int(height))


def _fit_image(path: Path, box_left, box_top, box_w, box_h):
    with Image.open(path) as im:
        w, h = im.size
    ratio = min(int(box_w) / w, int(box_h) / h)
    pic_w, pic_h = int(w * ratio), int(h * ratio)
    left = int(box_left) + (int(box_w) - pic_w) // 2
    top = int(box_top) + (int(box_h) - pic_h) // 2
    return left, top, pic_w, pic_h


def _add_table(slide, spec, left, top, width):
    from pptx.enum.text import MSO_ANCHOR

    columns = [str(c) for c in spec.get("columns", [])]
    rows = [[str(c) for c in row] for row in spec.get("rows", [])]
    row_h = Inches(float(spec.get("row_height", 0.42)))
    header_pt = float(spec.get("header_size", 13))
    body_pt = float(spec.get("body_size", 12))
    shape = slide.shapes.add_table(len(rows) + 1, max(len(columns), 1), left, top, width, row_h * (len(rows) + 1))
    table = shape.table
    weights = spec.get("col_widths")
    if weights and len(weights) >= len(columns):
        weights = [float(w) for w in weights[: len(columns)]]
        total = sum(weights) or 1.0
        for i, w in enumerate(weights):
            table.columns[i].width = int(width * w / total)
    for r in range(len(rows) + 1):
        for c in range(len(columns)):
            cell = table.cell(r, c)
            cell.margin_left = Inches(0.07)
            cell.margin_right = Inches(0.07)
            cell.margin_top = Inches(0.03)
            cell.margin_bottom = Inches(0.03)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
    for col, name in enumerate(columns):
        cell = table.cell(0, col)
        cell.text = name
        cell.fill.solid()
        cell.fill.fore_color.rgb = GREEN
        for para in cell.text_frame.paragraphs:
            for run in para.runs:
                run.font.size = Pt(header_pt)
                run.font.bold = True
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    for r, row in enumerate(rows, start=1):
        for c, value in enumerate(row[: len(columns)]):
            cell = table.cell(r, c)
            cell.text = value
            cell.fill.solid()
            cell.fill.fore_color.rgb = RGBColor(0xFF, 0xFF, 0xFF) if r % 2 else GREEN_LIGHT
            for para in cell.text_frame.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(body_pt)
                    run.font.color.rgb = INK


# --------------------------------------------------------------------------- #
# public entry
# --------------------------------------------------------------------------- #
def render(template: Path, data: dict, outline_dir: Path, out_file: Path) -> int:
    prs = Presentation(str(template))
    _drop_except(prs, {COVER, TOC, CONTENT, END})
    cover, toc_src, content_src, end = prs.slides[0], prs.slides[1], prs.slides[2], prs.slides[3]

    # ---- cover ----
    title_text = data.get("title", "")
    _set_text(_shape(cover, "Text 3"), title_text, size=float(data.get("cover_title_size", 24)))
    _set_text(_shape(cover, "Text 4"), data.get("subtitle", ""), size=18)
    _set_text(_shape(cover, "Text 6"), data.get("scene", ""), size=16)
    author, date = data.get("author", ""), data.get("date", "")
    meta = data.get("meta") or "    ".join(part for part in (f"汇报人：{author}" if author else "", date) if part)
    _set_text(_shape(cover, "Text 7"), meta, size=14)
    if "\n" in title_text:
        # two-line thesis title: give it room and pull the subtitle/scene rows down a little
        _move(_shape(cover, "Text 3"), Inches(0.7), Inches(1.02), Inches(6.3), Inches(0.95))
        _move(_shape(cover, "Text 4"), Inches(0.72), Inches(2.12), Inches(4.6), Inches(0.42))
        line = _shape(cover, "Shape 5")
        if line is not None:
            line.top = Inches(2.68)
        _move(_shape(cover, "Text 6"), Inches(0.72), Inches(2.9), Inches(5.2), Inches(0.4))

    # ---- TOC (optional) ----
    toc_slides = data.get("slides") or []
    toc_entries = data.get("toc")
    toc_slide = None
    if toc_entries is None and data.get("toc") is not False and data.get("show_toc"):
        toc_entries = [[s.get("title", ""), s.get("toc_note", "")] for s in toc_slides[:5]]
    toc_entries = list(toc_entries or [])[:5]
    if toc_entries:
        toc_slide = _clone_slide(prs, toc_src)
        nums = ["Text 5", "Text 9", "Text 13", "Text 17"]
        titles = ["Text 7", "Text 11", "Text 15", "Text 19"]
        notes = ["Text 8", "Text 12", "Text 16", "Text 20"]
        if len(toc_entries) > 4:
            # Clone the fourth TOC row downward so the template's 4-row TOC can list five sections.
            for name, dy in (("Text 17", 0), ("Shape 18", 0), ("Text 19", 0), ("Text 20", 0)):
                shape = _shape(toc_slide, name)
                if shape is None:
                    continue
                el = copy.deepcopy(shape._element)
                toc_slide.shapes._spTree.append(el)
                from pptx.util import Emu as _Emu
                el.xfrm.off.y = _Emu(int(shape.top) + Inches(1.16))
                # give the clone the trailing-row names used below
                el.nvSpPr.cNvPr.set("name", name + "b")
            nums.append("Text 17b")
            titles.append("Text 19b")
            notes.append("Text 20b")
        for i in range(min(len(toc_entries), 5)):
            entry = toc_entries[i] if i < len(toc_entries) else ["", ""]
            title = entry[0] if isinstance(entry, (list, tuple)) and entry else ""
            note = entry[1] if isinstance(entry, (list, tuple)) and len(entry) > 1 else ""
            _set_text(_shape(toc_slide, nums[i]), f"0{i + 1}", size=20, color=GREEN, bold=True)
            _set_text(_shape(toc_slide, titles[i]), title)
            _set_text(_shape(toc_slide, notes[i]), note)

    # ---- content source cleanup (keep header/footer chrome only) ----
    for name in ("Text 8", "Shape 10", "Shape 11", "Image 0", "Shape 12", "Text 13"):
        sh = _shape(content_src, name)
        if sh is not None:
            sh._element.getparent().remove(sh._element)

    # ---- content pages ----
    content_slides = []
    for page, spec in enumerate(toc_slides, start=1):
        slide = _clone_slide(prs, content_src)
        content_slides.append(slide)
        _set_text(_shape(slide, "Text 1"), spec.get("title", ""))
        _set_text(_shape(slide, "Text 7"), str(page), align=PP_ALIGN.RIGHT)

        bullets = spec.get("bullets") or []
        table_spec = spec.get("table")
        image = _image_path(spec.get("image"), outline_dir)
        has_media = bool(table_spec or image)

        body = _shape(slide, "Text 9")
        if body is not None:
            body.text_frame.word_wrap = True
            size = spec.get("font_size") or (22 if len(bullets) <= 3 else 20 if len(bullets) <= 4 else 18)
            if has_media:
                _move(body, Inches(0.62), Inches(1.35), Inches(5.55), Inches(5.2))
            else:
                _move(body, Inches(0.62), Inches(1.35), Inches(11.9), Inches(5.2))
            _set_bullets(body, bullets, size=size)

        if image is not None:
            if bullets:
                box = (Inches(6.45), Inches(1.45), Inches(6.3), Inches(5.1))
            else:
                # figure-only page: use the full content width
                box = (Inches(0.7), Inches(1.3), Inches(11.9), Inches(5.35))
            left, top, w, h = _fit_image(image, *box)
            slide.shapes.add_picture(str(image), Emu(left), Emu(top), width=Emu(w), height=Emu(h))
        if table_spec:
            if image is not None:
                left, top, width = Inches(6.45), Inches(1.45), Inches(6.3)
            elif bullets:
                left, top, width = Inches(6.45), Inches(1.45), Inches(6.3)
            else:
                left, top, width = Inches(1.2), Inches(1.5), Inches(10.9)
            _add_table(slide, table_spec, left, top, width)

        notes = spec.get("notes")
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    # ---- end page ----
    _set_text(_shape(end, "Text 3"), data.get("end_title", "谢谢观看"))
    _set_text(_shape(end, "Text 4"), data.get("end_subtitle", "Questions and Discussion"))
    _set_text(_shape(end, "Text 6"), data.get("end_meta") or meta, size=14)

    # ---- speaker notes / metadata (drop the template's English notes) ----
    cover.notes_slide.notes_text_frame.text = data.get("cover_notes", "")
    end.notes_slide.notes_text_frame.text = data.get("end_notes", "")
    cp = prs.core_properties
    cp.title = str(data.get("title", "")).replace("\n", "")
    cp.subject = str(data.get("subtitle", ""))
    cp.author = str(data.get("author", ""))
    cp.last_modified_by = str(data.get("author", ""))
    cp.keywords = str(data.get("keywords", ""))
    cp.comments = str(data.get("meta", ""))

    # ---- remove sources, order: cover / toc / contents / end ----
    for src in (toc_src, content_src):
        _drop_element(prs, src)
    ordered = [cover] + ([toc_slide] if toc_slide is not None else []) + content_slides + [end]
    _order(prs, ordered)

    # Renumber slide parts: cloned slides can inherit a partname that collides with a
    # template part we deleted, which would make the zip contain duplicate entries.
    from pptx.opc.packuri import PackURI

    for index, slide in enumerate(prs.slides, start=1):
        slide.part.partname = PackURI(f"/ppt/slides/slide{index}.xml")

    out_file.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_file))
    return len(ordered)


def _drop_element(prs, slide) -> None:
    xml = prs.slides._sldIdLst
    for sld in list(xml):
        if int(sld.id) == int(slide.slide_id):
            r_id = sld.rId
            xml.remove(sld)
            prs.part.drop_rel(r_id)
            return


def _image_path(value, outline_dir: Path):
    if not value:
        return None
    for candidate in (outline_dir / value, Path.cwd() / value, outline_dir.parent.parent / value):
        if candidate.is_file():
            return candidate
    return None
