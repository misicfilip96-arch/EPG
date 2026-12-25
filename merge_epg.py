#!/usr/bin/env python3
import gzip
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

SOURCES = [
    ("RS1", "https://epgshare01.online/epgshare01/epg_ripper_RS1.xml.gz"),
    ("SPORTKLUB1", "https://epgshare01.online/epgshare01/epg_ripper_SPORTKLUB1.xml.gz"),
    ("BA1", "https://epgshare01.online/epgshare01/epg_ripper_BA1.xml.gz"),
    ("HR1", "https://epgshare01.online/epgshare01/epg_ripper_HR1.xml.gz"),
]
OUT = Path("epg.xml.gz")
STATUS = Path("status.txt")
MAP = Path(__file__).with_name("channel_map.json")

def load_xml(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 XMLTV-Merger/2.0"})
    with urllib.request.urlopen(request, timeout=120) as response:
        raw = response.read()
    root = ET.fromstring(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    if root.tag != "tv":
        raise ValueError("Not XMLTV")
    return root

def normalize(value):
    return "".join(c for c in (value or "").casefold() if c.isalnum())

def redact(url):
    secrets = [v for values in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).values()
               for v in values if v]
    def clean(value):
        value = re.sub(r"https?://[^\s<>]+", "[link removed]", value or "", flags=re.I)
        for secret in secrets:
            for variant in {secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)}:
                value = value.replace(variant, "[redacted]")
        return value
    return clean

def safe_programme(source, target, clean):
    attrs = {"channel": target}
    for field in ("start", "stop"):
        value = source.get(field, "")
        if re.fullmatch(r"\d{12,14}(?: [+-]\d{4})?", value):
            attrs[field] = value
    if "start" not in attrs:
        return None
    result = ET.Element("programme", attrs)
    for child in source:
        if child.tag not in {"title", "sub-title", "desc", "category"}:
            continue
        lang = child.get("lang", "")
        a = {"lang": lang} if re.fullmatch(r"[A-Za-z-]{2,12}", lang) else {}
        ET.SubElement(result, child.tag, a).text = clean("".join(child.itertext()))
    return result if result.find("title") is not None else None

def index(root):
    channels = {c.get("id"): c for c in root.findall("channel") if c.get("id")}
    programmes = defaultdict(list)
    for p in root.findall("programme"):
        cid = p.get("channel")
        if cid in channels and p.find("title") is not None:
            programmes[cid].append(p)
    return channels, programmes

def dedupe(items):
    seen = set()
    for p in items:
        key = (p.get("channel"), p.get("start"), p.get("stop"), p.findtext("title"))
        if key not in seen:
            seen.add(key)
            yield p

def supplement(channels, programmes, targets, root, url):
    _, source_programmes = index(root)
    normalized = defaultdict(set)
    for cid in source_programmes:
        normalized[normalize(cid)].add(cid)
    clean = redact(url)
    added = 0
    count = 0
    for target, info in targets.items():
        if programmes.get(target):
            continue
        candidate = None
        for source_id in [target] + info["ids"]:
            if source_id in source_programmes:
                candidate = source_id
                break
            found = normalized.get(normalize(source_id), set())
            if len(found) == 1:
                candidate = next(iter(found))
                break
        if not candidate:
            continue
        items = [safe_programme(p, target, clean) for p in source_programmes[candidate]]
        items = list(dedupe(p for p in items if p is not None))
        if not items:
            continue
        if target not in channels:
            channel = ET.Element("channel", {"id": target})
            ET.SubElement(channel, "display-name").text = (info["names"] or [target])[0]
            channels[target] = channel
        programmes[target] = items
        added += 1
        count += len(items)
    return added, count

def main():
    targets = json.loads(MAP.read_text(encoding="utf-8"))
    channels = {}
    programmes = {}
    status = []
    for name, url in SOURCES:
        try:
            src_channels, src_programmes = index(load_xml(url))
        except Exception as exc:
            # Existing public sources remain available independently.
            status.append(f"{name}: unavailable ({type(exc).__name__})")
            continue
        kept = 0
        for cid, ch in src_channels.items():
            if cid not in channels:
                channels[cid] = ch
            if not programmes.get(cid) and src_programmes.get(cid):
                channels[cid] = ch
                programmes[cid] = list(dedupe(src_programmes[cid]))
                kept += 1
        status.append(f"{name}: {len(src_channels)} channels; {kept} with programmes kept")
    if not programmes:
        raise RuntimeError("No public sources returned programmes; previous EPG retained")
    url = os.environ.get("TREX_EPG_URL", "").strip()
    if url:
        try:
            root = load_xml(url)
            added, count = supplement(channels, programmes, targets, root, url)
            status.append(f"TREX: {added} additional channels; {count} programmes")
        except Exception as exc:
            status.append(f"TREX unavailable ({type(exc).__name__}); public sources retained")
    else:
        status.append("TREX disabled: secret missing")
    tv = ET.Element("tv", {"generator-info-name": "EPG merger"})
    tv.extend(channels.values())
    for items in programmes.values():
        tv.extend(items)
    with gzip.open(OUT, "wb", compresslevel=9) as f:
        f.write(ET.tostring(tv, encoding="utf-8", xml_declaration=True))
    status += [f"Generated UTC: {datetime.now(timezone.utc).isoformat()}",
               f"Unique channel IDs: {len(channels)}",
               f"Programmes: {sum(map(len, programmes.values()))}",
               f"Playlist IDs with programmes: {len(set(programmes) & set(targets))}/{len(targets)}",
               "Priority: RS1 > SPORTKLUB1 > BA1 > HR1 > TREX"]
    STATUS.write_text("\n".join(status) + "\n", encoding="utf-8")
    print("\n".join(status))

if __name__ == "__main__":
    main()
