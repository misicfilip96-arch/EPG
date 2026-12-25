#!/usr/bin/env python3
import gzip
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

SOURCES = [
    ("RS1", "https://epgshare01.online/epgshare01/epg_ripper_RS1.xml.gz"),
    ("SPORTKLUB1", "https://epgshare01.online/epgshare01/epg_ripper_SPORTKLUB1.xml.gz"),
    ("BA1", "https://epgshare01.online/epgshare01/epg_ripper_BA1.xml.gz"),
    ("HR1", "https://epgshare01.online/epgshare01/epg_ripper_HR1.xml.gz"),
]
EXTRA = ["UK1", "DE1", "AT1", "IT1", "ES1", "FR1", "NL1", "BE2", "GR1", "TR1", "TR3", "PT1", "SE1", "NO1", "DK1", "FI1", "AR1", "BR1", "BR2", "CL1", "MX1", "CO1"]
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

def name_key(value):
    value = re.sub(r"\s*\((?:UK|GB|DE|AT|IT|ES|FR|NL|BE|GR|TR|PT|SE|NO|DK|FI|AR|BR|CL|MX|CO|RS|HR|BIH|BA|SLO|SI|ME|MK)\)\s*$", "", value or "", flags=re.I)
    value = re.sub(r"\s+(?:SLO|BIH|SRB|CG|MK)$", "", value, flags=re.I)
    value = re.sub(r"[\s._-]+(?:HD|FHD|UHD|4K|SD)$", "", value, flags=re.I)
    return normalize(value)

def channel_country(cid):
    m = re.search(r"\.([a-z]{2})$", cid, re.I)
    return m.group(1).lower() if m else ""

def public_matches(channels, programmes, targets, public_index):
    # All public candidates are considered together; ambiguous names are skipped.
    # Full IDs and known provider aliases are preferred to exact-name matches.
    norm_ids = defaultdict(set)
    by_name = defaultdict(set)
    for cid,(ch,items) in public_index.items():
        norm_ids[normalize(cid)].add(cid)
        c = channel_country(cid)
        if c:
            short = cid[:-3]
            for name in [short] + [d.text for d in ch.findall("display-name")]:
                if name_key(name): by_name[(c,name_key(name))].add(cid)
    count = 0
    for target,info in targets.items():
        if programmes.get(target): continue
        exact = None
        for candidate in [target]+info.get("ids",[]):
            if candidate in public_index:
                exact = candidate
                break
            hits = norm_ids.get(normalize(candidate),set())
            if len(hits)==1:
                exact=next(iter(hits))
                break
        if not exact:
            hits = {cid for c in info.get("countries",[]) for n in info.get("names",[])
                    for cid in by_name.get((c,name_key(n)),set())}
            if len(hits)==1: exact=next(iter(hits))
        if not exact: continue
        ch,items=public_index[exact]
        mapped = []
        for p in items:
            item = safe_programme(p,target,lambda value:value or "")
            if item is not None: mapped.append(item)
        if not mapped: continue
        if target not in channels:
            result=ET.Element("channel",{"id":target})
            ET.SubElement(result,"display-name").text=(info.get("names") or [target])[0]
            channels[target]=result
        programmes[target]=list(dedupe(mapped))
        count+=1
    return count

def fetch_extra(name):
    url=f"https://epgshare01.online/epgshare01/epg_ripper_{name}.xml.gz"
    try:
        ch,pr=index(load_xml(url))
        return name,ch,pr,None
    except Exception as exc:
        return name,{}, {},type(exc).__name__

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
    public_snapshot = {cid:(channels[cid],items) for cid,items in programmes.items() if cid in channels}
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
    # Extra public guides only add requested IDs: never publish thousands of
    # unrelated channels or overwrite the existing sources/previous TREX match.
    public_index = public_snapshot
    with ThreadPoolExecutor(max_workers=4) as pool:
        for name,ch,pr,error in pool.map(fetch_extra,EXTRA):
            if error:
                status.append(f"{name}: unavailable ({error})")
                continue
            for cid,items in pr.items():
                if cid not in public_index: public_index[cid]=(ch[cid],items)
            status.append(f"{name}: {len(pr)} channels with programmes available")
    extra_count=public_matches(channels,programmes,targets,public_index)
    status.append(f"Extra public guides: {extra_count} additional playlist IDs")
    tv = ET.Element("tv", {"generator-info-name": "EPG merger"})
    tv.extend(channels.values())
    for items in programmes.values():
        tv.extend(items)
    with gzip.open(OUT, "wb", compresslevel=9) as f:
        f.write(ET.tostring(tv, encoding="utf-8", xml_declaration=True))
    status += [f"Generated UTC: {datetime.now(timezone.utc).isoformat()}",
               f"Unique channel IDs: {len(channels)}",
               f"Programmes: {sum(map(len, programmes.values()))}",
               f"Original playlist IDs with programmes: {sum(bool(programmes.get(t)) for t,d in targets.items() if not d.get('new'))}/{sum(not d.get('new') for d in targets.values())}",
               f"New IDs matched: {sum(bool(programmes.get(t)) for t,d in targets.items() if d.get('new'))}",
               "Priority: RS1 > SPORTKLUB1 > BA1 > HR1 > TREX > extra public guides",
               "MATCHED_NEW_IDS=" + ",".join(sorted(t for t,d in targets.items() if d.get("new") and programmes.get(t)))]
    STATUS.write_text("\n".join(status) + "\n", encoding="utf-8")
    print("\n".join(status))

if __name__ == "__main__":
    main()
