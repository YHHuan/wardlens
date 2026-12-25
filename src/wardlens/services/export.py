from __future__ import annotations

import csv
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary
from wardlens.security.deidentify import clean_clinical_headers
from wardlens.services.clinical_brief import clinical_brief
from wardlens.services.rounding import build_rounding_view

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_NS = "http://www.w3.org/XML/1998/namespace"
ET.register_namespace("w", W_NS)


def _w(name: str) -> str:
    return f"{{{W_NS}}}{name}"


def _clean_xml_text(value: object) -> str:
    text = str(value or "")
    return "".join(
        character
        for character in text
        if character in "\t\n\r"
        or 0x20 <= ord(character) <= 0xD7FF
        or 0xE000 <= ord(character) <= 0xFFFD
        or 0x10000 <= ord(character) <= 0x10FFFF
    )


def _append_paragraph(
    parent: ET.Element,
    text: object,
    *,
    bold: bool = False,
    italic: bool = False,
    size: int = 16,
) -> ET.Element:
    paragraph = ET.SubElement(parent, _w("p"))
    paragraph_properties = ET.SubElement(paragraph, _w("pPr"))
    ET.SubElement(paragraph_properties, _w("spacing"), {_w("after"): "0"})
    run = ET.SubElement(paragraph, _w("r"))
    run_properties = ET.SubElement(run, _w("rPr"))
    if bold:
        ET.SubElement(run_properties, _w("b"))
    if italic:
        ET.SubElement(run_properties, _w("i"))
    ET.SubElement(run_properties, _w("sz"), {_w("val"): str(size)})
    ET.SubElement(run_properties, _w("szCs"), {_w("val"): str(size)})
    node = ET.SubElement(run, _w("t"), {f"{{{XML_NS}}}space": "preserve"})
    node.text = _clean_xml_text(text)
    return paragraph


_WIDTHS = (2120, 4400, 4130, 4870)
_HEADINGS = ("病人 / 快照", "病況與待辦", "生命徵象 / 檢驗", "用藥與報告摘要")


def _excerpt(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…（節錄）"


def _measurements(view):
    lines = []
    for group in ("vitals", "trends"):
        last_stamp = None
        for row in view[group]:
            if row["label"] not in {
                "T",
                "BP",
                "SBP",
                "DBP",
                "HR",
                "RR",
                "SpO₂",
                "體重",
                "WBC",
                "Hb",
                "PLT",
                "ANC",
                "Na",
                "K",
                "Cr",
                "CRP",
            }:
                continue
            label = row["label"] + (" " + row["specimen"] if row["specimen"] else "")
            latest = row["latest_known"]
            if not latest:
                lines.append(label + " 時間或數值待核")
                continue
            value = latest["value"]
            if group == "trends" and row["chartable"]:
                value = " → ".join(p["value"] for p in row["values"][-3:])
            stamp = latest["timestamp"][: 16 if latest["time_precision"] != "day" else 10].replace(
                "T", " "
            )
            if stamp != last_stamp:
                lines.append(("量測 " if group == "vitals" else "末筆 ") + stamp)
                last_stamp = stamp
            unit = row["unit"]
            lines.append(
                f"{label}  {value} {unit if unit and not value.endswith(unit) else ''}".replace(
                    "  ", " "
                )
            )
    return lines or ["未辨識量測值，核對原文"]


def _row(patient, bundle, extra, ai):
    p = bundle.patient if bundle else patient
    loc = (extra["label"] + "（手填）") if extra.get("label") else p.display_location
    identity = [
        loc or "床位未核對",
        p.name,
        "MRN " + p.histno,
        " ".join(filter(None, (p.age, p.sex))),
    ]
    actions = ["□ " + s for s in extra.get("tasks", ())]
    if extra.get("note"):
        actions.append("筆記\n" + _excerpt(extra["note"], 300))
    if not bundle:
        return (
            "\n".join(identity),
            "\n".join([*actions, "尚未載入；不可解讀為無待辦。"]),
            "未讀取",
            "未讀取",
        )
    identity.append(bundle.fetched_at.astimezone(EMR_TIMEZONE).strftime("%m/%d %H:%M"))
    view = build_rounding_view(bundle, include_content=False)
    brief = clinical_brief(bundle)
    if view["warnings"] or brief["warnings"] or bundle.coverage.get("shift"):
        identity.append("部分資料待核")
    if view["todo_kind"] == "todo":
        actions.extend("□ " + s for s in view["todos"])
    elif view["todos"]:
        actions.append("入院摘錄（非待辦）\n" + _excerpt("\n".join(view["todos"]), 190))
    if not actions:
        actions.append("未辨識待辦，請核對病程")
    if view["todo_kind"] != "excerpt":
        notes = bundle.records_of("progress_note") or bundle.records_of("admission_note")
        if notes:
            text = clean_clinical_headers(notes[0].content)[0]
            text = " ".join(
                line.strip()
                for line in text.splitlines()
                if line.strip() and line.strip() not in view["todos"]
            )
            if text:
                actions.insert(0, "病歷節錄\n" + _excerpt(text, 170))
    actions.append("□ ____________________")
    summary = []
    if ai and extra.get("ai"):
        summary = ["AI 整理 · 已選入", extra["ai"]]
    else:
        if ai:
            summary.append("未選入 AI，使用本機摘要")
        meds = brief["medications"]
        summary.extend(["用藥節錄", *(meds[:7] or ["未辨識，請核對醫囑"])])
        if len(meds) > 7 or brief["saline"]:
            summary.append("另有用藥或沖管，見原醫囑")
        summary.extend(
            [
                "近期報告",
                *([_excerpt(r, 100) for r in brief["reports"][:3]] or ["未取得可核對報告"]),
            ]
        )
    return tuple("\n".join(col) for col in (identity, actions, _measurements(view), summary))


def rounds_text(patients, bundles, extras, ai):
    blocks = ["WardLens 查房單  ·  機密  ·  節錄請核對原文"]
    for p in patients:
        row = _row(p, bundles.get(p.local_key), extras[p.local_key], ai)
        blocks.append(
            "\n".join(f"【{label}】\n{value}" for label, value in zip(_HEADINGS, row, strict=True))
        )
    return "\n\n──────────────────\n\n".join(blocks)


def _document_xml(patients, bundles, doctor_id, extras, ai):
    document = ET.Element(_w("document"))
    body = ET.SubElement(document, _w("body"))
    stamp = datetime.now(EMR_TIMEZONE).strftime("%Y/%m/%d %H:%M")
    mode = "AI 整理" if ai else "本機整理"
    _append_paragraph(
        body, f"WardLens    查房單   /   {mode}     {stamp}    {doctor_id}", bold=True, size=23
    )
    _append_paragraph(
        body,
        "機密醫療資料    ·    僅節錄，請逐項核對原始病歷與目前床位    ·    箭頭依時間由舊至新，日期為末筆",
    )
    table = ET.SubElement(body, _w("tbl"))
    props = ET.SubElement(table, _w("tblPr"))
    ET.SubElement(props, _w("tblStyle"), {_w("val"): "TableGrid"})
    ET.SubElement(props, _w("tblW"), {_w("w"): str(sum(_WIDTHS)), _w("type"): "dxa"})
    ET.SubElement(props, _w("tblLayout"), {_w("type"): "fixed"})
    pad = ET.SubElement(props, _w("tblCellMar"))
    for edge in ("top", "left", "bottom", "right"):
        ET.SubElement(pad, _w(edge), {_w("w"): "95", _w("type"): "dxa"})
    grid = ET.SubElement(table, _w("tblGrid"))
    for w in _WIDTHS:
        ET.SubElement(grid, _w("gridCol"), {_w("w"): str(w)})
    for i, p in enumerate([None, *patients]):
        row = ET.SubElement(table, _w("tr"))
        trpr = ET.SubElement(row, _w("trPr"))
        ET.SubElement(trpr, _w("cantSplit"))
        if not i:
            ET.SubElement(trpr, _w("tblHeader"))
        values = (
            _HEADINGS
            if not p
            else _row(p, bundles.get(p.local_key), extras.get(p.local_key, {}), ai)
        )
        for j, (width, text) in enumerate(zip(_WIDTHS, values, strict=True)):
            cell = ET.SubElement(row, _w("tc"))
            tc = ET.SubElement(cell, _w("tcPr"))
            ET.SubElement(tc, _w("tcW"), {_w("w"): str(width), _w("type"): "dxa"})
            color = (
                "C7E7E4" if not i else "EDF6F5" if not j else "F6F8FA" if i % 2 == 0 else "FFFFFF"
            )
            ET.SubElement(tc, _w("shd"), {_w("val"): "clear", _w("fill"): color})
            for n, line in enumerate(_clean_xml_text(text).splitlines() or [""]):
                bold = (
                    not i
                    or (not j and n < 2)
                    or line in ("用藥節錄", "近期報告", "AI 整理 · 已選入", "筆記", "病歷節錄")
                )
                _append_paragraph(cell, line, bold=bold, size=19 if bold else 17)
    section = ET.SubElement(body, _w("sectPr"))
    ET.SubElement(
        section, _w("pgSz"), {_w("w"): "16838", _w("h"): "11906", _w("orient"): "landscape"}
    )
    ET.SubElement(
        section, _w("pgMar"), {_w(edge): "620" for edge in ("top", "bottom", "left", "right")}
    )
    return ET.tostring(document, encoding="utf-8", xml_declaration=True)


def _core_xml() -> bytes:
    namespaces = {
        "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
        "dc": "http://purl.org/dc/elements/1.1/",
        "dcterms": "http://purl.org/dc/terms/",
        "dcmitype": "http://purl.org/dc/dcmitype/",
        "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    }
    for prefix, uri in namespaces.items():
        ET.register_namespace(prefix, uri)
    root = ET.Element(f"{{{namespaces['cp']}}}coreProperties")
    ET.SubElement(root, f"{{{namespaces['dc']}}}title").text = "WardLens patient list"
    ET.SubElement(root, f"{{{namespaces['dc']}}}creator").text = "WardLens"
    created = ET.SubElement(
        root,
        f"{{{namespaces['dcterms']}}}created",
        {f"{{{namespaces['xsi']}}}type": "dcterms:W3CDTF"},
    )
    created.text = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


CONTENT_TYPES = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>
"""

ROOT_RELS = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>
"""

DOCUMENT_RELS = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>
"""

STYLES_XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Aptos" w:eastAsia="Microsoft JhengHei" w:hAnsi="Aptos"/><w:sz w:val="16"/><w:szCs w:val="16"/></w:rPr></w:rPrDefault></w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
  <w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders><w:top w:val="single" w:sz="4" w:color="A7C1C0"/><w:left w:val="single" w:sz="4" w:color="auto"/><w:bottom w:val="single" w:sz="4" w:color="auto"/><w:right w:val="single" w:sz="4" w:color="auto"/><w:insideH w:val="single" w:sz="4" w:color="auto"/><w:insideV w:val="single" w:sz="4" w:color="auto"/></w:tblBorders></w:tblPr></w:style>
</w:styles>
"""

APP_XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>WardLens</Application><AppVersion>0.3</AppVersion>
</Properties>
"""


def export_patient_list_csv(patients: list[PatientSummary], path: Path) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Ward", "Bed", "Name", "HistNo", "Age", "Sex", "CaseNo"])
        for patient in patients:
            writer.writerow(
                [
                    *patient.export_location,
                    patient.name,
                    patient.histno,
                    patient.age,
                    patient.sex,
                    patient.case_no,
                ]
            )
    return path


def export_patient_list_docx(
    patients: list[PatientSummary],
    bundles: dict[str, PatientBundle],
    path: Path,
    *,
    doctor_id: str = "",
    extras=None,
    ai=False,
) -> Path:
    parts = {
        "[Content_Types].xml": CONTENT_TYPES,
        "_rels/.rels": ROOT_RELS,
        "docProps/core.xml": _core_xml(),
        "docProps/app.xml": APP_XML,
        "word/document.xml": _document_xml(patients, bundles, doctor_id, extras or {}, ai),
        "word/styles.xml": STYLES_XML,
        "word/_rels/document.xml.rels": DOCUMENT_RELS,
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as document:
        for name, content in parts.items():
            document.writestr(name, content)
    return path
