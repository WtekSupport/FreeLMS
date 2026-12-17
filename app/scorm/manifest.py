from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote
import xml.etree.ElementTree as ET

from defusedxml import ElementTree as SafeET


@dataclass(frozen=True)
class ManifestInfo:
    title: str
    scorm_version: str  # '1.2' | '2004'
    entry_href: str


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def _attr_ci(elem: ET.Element, name: str) -> str | None:
    target = name.lower()
    for k, v in elem.attrib.items():
        if _local_name(k) == target:
            return v
    return None


def _detect_scorm_version(root: ET.Element) -> str:
    raw_xml_attrs = " ".join(f"{k}={v}" for k, v in root.attrib.items()).lower()
    if "adlcp_v1p3" in raw_xml_attrs or "imsss" in raw_xml_attrs:
        return "2004"

    for elem in root.iter():
        if _local_name(elem.tag) == "schemaversion" and elem.text:
            text = elem.text.strip().lower()
            if "2004" in text or "1.3" in text:
                return "2004"
            if "1.2" in text:
                return "1.2"
        if "adlcp_v1p3" in elem.tag.lower():
            return "2004"
    return "1.2"


def parse_imsmanifest(manifest_path: Path, fallback_title: str) -> ManifestInfo:
    try:
        tree = SafeET.parse(str(manifest_path))
        root = tree.getroot()
    except Exception as exc:
        raise ValueError(f"Ошибка разбора imsmanifest.xml: {exc}") from exc

    scorm_version = _detect_scorm_version(root)

    resources: dict[str, tuple[str, str]] = {}
    resource_order: list[tuple[str, str]] = []
    for elem in root.iter():
        if _local_name(elem.tag) == "resource":
            ident = elem.attrib.get("identifier", "").strip()
            href = (elem.attrib.get("href") or "").strip()
            scorm_type = (_attr_ci(elem, "scormType") or "").strip().lower()
            if href:
                resource_order.append((href, scorm_type))
                if ident:
                    resources[ident] = (href, scorm_type)

    orgs_elem = None
    for elem in root:
        if _local_name(elem.tag) == "organizations":
            orgs_elem = elem
            break

    title = ""
    entry_href = ""

    if orgs_elem is not None:
        default_org_id = orgs_elem.attrib.get("default", "").strip()
        orgs = [c for c in orgs_elem if _local_name(c.tag) == "organization"]
        chosen_org = None
        if default_org_id:
            for org in orgs:
                if org.attrib.get("identifier", "").strip() == default_org_id:
                    chosen_org = org
                    break
        if chosen_org is None and orgs:
            chosen_org = orgs[0]

        if chosen_org is not None:
            for child in chosen_org:
                if _local_name(child.tag) == "title" and child.text:
                    title = child.text.strip()
                    break
            first_any_href = ""
            for item in chosen_org.iter():
                if _local_name(item.tag) == "item":
                    ref = item.attrib.get("identifierref", "").strip()
                    if ref and ref in resources:
                        href, stype = resources[ref]
                        if stype == "sco":
                            entry_href = href
                            break
                        if not first_any_href:
                            first_any_href = href
            if not entry_href:
                entry_href = first_any_href

    if not entry_href:
        for href, stype in resource_order:
            if stype == "sco":
                entry_href = href
                break
    if not entry_href and resource_order:
        entry_href = resource_order[0][0]

    if not entry_href:
        raise ValueError("В imsmanifest.xml не найдена точка входа (href)")

    clean_href = unquote(entry_href).lstrip("./").lstrip("/")
    if not clean_href or ".." in Path(clean_href).parts:
        raise ValueError(f"Некорректная точка входа в манифесте: {entry_href}")

    return ManifestInfo(
        title=title or fallback_title,
        scorm_version=scorm_version,
        entry_href=clean_href,
    )
