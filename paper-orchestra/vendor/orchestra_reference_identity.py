"""Offline audit of PaperOrchestra generated bibliography and retained retrieval receipts.

Narrowly scoped to the generated braced-literal format, not a general BibTeX
parser. No network, PDF rendering, model calls, repair, or upstream code imports.
"""
from __future__ import annotations
import argparse
from collections import defaultdict, Counter
import hashlib
import html
import json
from pathlib import Path
import re
import sys
import unicodedata


class AuditError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise AuditError(message)


def read(root, rel):
    path = (root / rel).resolve()
    require(path.is_relative_to(root.resolve()) and path.is_file(), f"Missing or outside audit root: {rel}")
    return path.read_bytes()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, f"Duplicate JSON key: {key}")
        out[key] = value
    return out


def decode(data):
    return json.loads(data, object_pairs_hook=unique_object)


def canonical(record):
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def parse_bib(text):
    """Parse only the literal {value} fields emitted by this generator."""
    pos, out = 0, {}
    def skip():
        nonlocal pos
        while pos < len(text) and text[pos].isspace():
            pos += 1
    def take(pattern):
        nonlocal pos
        skip()
        m = re.match(pattern, text[pos:])
        require(m is not None, f"Unsupported BibTeX syntax at character {pos}")
        pos += m.end()
        return m
    while True:
        skip()
        if pos == len(text):
            break
        kind = take(r"@(article|inproceedings)\s*\{").group(1)
        key = take(r"([^,{}\s]+)\s*,").group(1)
        require(key not in out, f"Duplicate BibTeX key: {key}")
        fields = {}
        while True:
            field = take(r"([a-zA-Z]+)\s*=\s*\{").group(1).lower()
            require(field not in fields, f"Duplicate field: {key}/{field}")
            start, depth = pos, 1
            while pos < len(text) and depth:
                ch = text[pos]
                if ch == "\\" and pos + 1 < len(text):
                    pos += 2
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                pos += 1
            require(depth == 0, f"Unclosed field: {key}/{field}")
            fields[field] = text[start:pos-1]
            skip()
            require(pos < len(text), f"Unclosed entry: {key}")
            if text[pos] == "}":
                pos += 1
                break
            take(",")
            skip()
            if pos < len(text) and text[pos] == "}":
                pos += 1
                break
        out[key] = (kind, fields)
    return out


def escaped(value):
    return re.sub(r"(?<!\\)([&%#_])", r"\\\1", str(value))


def library(root):
    mapping = decode(read(root, "citation_map.json"))
    entries = parse_bib(read(root, "references.bib").decode())
    require(isinstance(mapping, dict) and mapping and set(mapping) == set(entries), "Library key sets differ or empty")
    for key, record in mapping.items():
        require(isinstance(record, dict) and record.get("citation_key") == key
                and isinstance(record.get("title"), str) and record["title"].strip()
                and isinstance(record.get("abstract"), str) and record["abstract"].strip()
                and isinstance(record.get("authors"), list) and all(isinstance(a, str) for a in record["authors"])
                and isinstance(record.get("year"), int) and not isinstance(record["year"], bool),
                f"Incomplete or invalid map: {key}")
        _, fields = entries[key]
        for field, expected in {
            "title": escaped(record["title"]),
            "author": escaped(" and ".join(record["authors"]) or "Unknown"),
            "year": str(record["year"]),
        }.items():
            require(fields.get(field) == expected, f"Metadata differs: {key}/{field}")
    return mapping, entries


def stripped(value):
    return html.unescape(re.sub(r"<[^>]+>", " ", value or "")).strip()


def crossref(item):
    date = (item.get("published") or item.get("issued") or {}).get("date-parts", [[]])[0]
    pubdate = "-".join([str(date[0])] + [str(x).zfill(2) for x in date[1:3]]) if len(date) >= 2 else None
    authors = []
    for a in item.get("author", []):
        name = " ".join(x for x in (a.get("given"), a.get("family")) if x)
        authors.append({"name": name or a.get("name", "Unknown")})
    journal = next(iter(item.get("container-title") or []), "")
    return dict(title=stripped(next(iter(item.get("title") or []), "")), authors=authors,
                venue=journal, year=date[0] if date else None, abstract=stripped(item.get("abstract")),
                citationCount=item.get("is-referenced-by-count", 0),
                journal=dict(name=journal, volume=item.get("volume"), pages=item.get("page"))
                    if item.get("type") == "journal-article" else None,
                publicationDate=pubdate, sourceDatePrecision=("day" if len(date) >= 3 else "month" if len(date)==2 else "year"),
                externalIds={"DOI": item.get("DOI")}, url=item.get("URL"))


def openalex(item):
    # Rebuild ordered abstract tokens from the retained inverted index.
    words = sorted((position, token) for token, positions in (item.get("abstract_inverted_index") or {}).items() for position in positions)
    require(len({p for p, _ in words}) == len(words), "Ambiguous OpenAlex abstract token positions")
    source = (item.get("primary_location") or {}).get("source") or {}
    venue = source.get("display_name", "")
    biblio = item.get("biblio") or {}
    return dict(title=item.get("title", ""),
                authors=[{"name": (a.get("author") or {}).get("display_name", "Unknown")} for a in item.get("authorships", [])],
                venue=venue, year=item.get("publication_year"), abstract=" ".join(t for _, t in words),
                citationCount=item.get("cited_by_count", 0),
                journal=dict(name=venue, volume=biblio.get("volume"), pages="-".join(str(biblio[k]) for k in ("first_page","last_page") if biblio.get(k)))
                    if source.get("type") == "journal" else None,
                publicationDate=item.get("publication_date"), externalIds={"DOI": item.get("doi"), "OpenAlex":item.get("id")},
                url=item.get("doi") or item.get("id"))


def response_records(event):
    body = event["response"]
    if event["status"] != 200:
        return []
    require(isinstance(body, dict), "Successful response is not a JSON object")
    provider = event["provider"]
    if provider == "semantic-scholar":
        return body.get("data", [])
    if provider == "crossref":
        return [crossref(i) for i in (body.get("message") or {}).get("items", [])]
    if provider == "openalex":
        return [openalex(i) for i in body.get("results", [])]
    raise AuditError(f"Unknown provider: {provider}")


def map_identity(record, selected=False):
    abstract = record.get("abstract") or ""
    if selected and len(abstract) > 1500:
        abstract = abstract[:1500] + "... [Truncated]"
    authors = [a["name"] for a in record["authors"]] if selected else record["authors"]
    return canonical([record["title"], authors, record.get("year"), record.get("venue") or "arXiv", abstract.strip()])


def query_normal(title):
    return "".join(ch.casefold() for ch in unicodedata.normalize("NFC", title) if ch.isalnum())


def doi(record):
    raw = (record.get("externalIds") or {}).get("DOI")
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", raw.strip(), flags=re.I).lower() if raw else None


def audit_run(root):
    libdir = (root / "literature_agent_output").resolve()
    require(libdir.is_relative_to(root.resolve()), "Library directory outside audit root")
    mapping, entries = library(libdir)
    lib = read(root, "literature_agent_output/references.bib")
    work = "content_refinement_workdir/"
    for copy in (work+"references.bib", "latex_writeup/references.bib"):
        require(read(root, copy) == lib, f"Library handoff mismatch: {copy}")
    final_tex = read(root, work+"final_refined_paper.tex")
    final_pdf = read(root, work+"final_refined_paper.pdf")
    require(read(root, "final_paper.pdf") == final_pdf, "Final PDF handoff mismatch")
    matches = []
    require((root/work).resolve().is_relative_to(root.resolve()), "Work directory outside audit root")
    for p in (root/work).glob("*.aux"):
        try:
            if read(root, work+p.stem+".tex") == final_tex and read(root, work+p.stem+".pdf") == final_pdf:
                matches.append(p.stem)
        except AuditError:
            continue
    require(matches, "No retained byte-identical final candidate")
    candidate = sorted(matches)[0]
    aux = read(root, work+candidate+".aux").decode()
    cited = {k.strip() for group in re.findall(r"\\citation\{([^}]+)\}", aux) for k in group.split(",") if k.strip()}
    if "*" in cited:
        cited = (cited - {"*"}) | set(mapping)
    resolved = set(re.findall(r"\\bibcite\{([^}]+)\}", aux))
    items = set(re.findall(r"\\bibitem(?:\[[\s\S]*?\])?\s*\{([^{}]+)\}", read(root, work+candidate+".bbl").decode()))
    require(cited and cited <= resolved and cited <= items <= set(mapping), "Unknown or unresolved final citation")
    require(re.findall(r"\\bibdata\{([^}]+)\}", aux) in [["references"],["references.bib"]], "Unexpected BibTeX database")

    responses, selections, receipt_names = defaultdict(list), [], set()
    provider_count = Counter()
    last_seq = -1
    for line in read(root, "execution/trace.jsonl").splitlines():
        trace = decode(line)
        require(isinstance(trace.get("seq"), int) and trace["seq"] > last_seq, "Nonmonotonic trace sequence")
        last_seq = trace["seq"]
        if trace.get("event") != "reference_retrieval":
            continue
        name = Path(trace["path"]).name
        require(name not in receipt_names, f"Duplicate reference receipt: {name}")
        receipt_names.add(name)
        data = read(root, "execution/reference_retrieval/"+name)
        require(digest(data) == trace["sha256"], f"Receipt hash mismatch: {name}")
        event = decode(data)
        seq = trace["seq"]
        if event["event"] == "reference_response":
            for record in response_records(event):
                responses[(event["provider"], canonical(record))].append((seq, name, trace["sha256"]))
            provider_count[event["provider"]+"/"+str(event["status"])] += 1
        elif event["event"] == "reference_selected":
            selections.append((seq, name, trace["sha256"], event))
    identities = defaultdict(list)
    for key, rec in mapping.items():
        identities[map_identity(rec)].append(key)
    bound, by_key, warnings = [], defaultdict(list), []
    for seq, name, hash_, event in selections:
        selected = event["record"]
        # Match complete normalized record, not just title or DOI, and require an
        # earlier successful receipt. Concurrent calls may share identical records.
        matches = [r for r in responses[(event["provider"], canonical(selected))] if r[0] < seq]
        require(matches, f"No preceding matching raw provider record: receipt {name}")
        keys = identities[map_identity(selected, selected=True)]
        require(len(keys) == 1, f"Selection has no unique citation-map identity: {name}")
        key = keys[0]
        record = {"key":key, "provider":event["provider"], "sequence":seq, "receipt":name, "sha256":hash_,
                  "matching_prior_responses":[{"sequence":s,"receipt":n,"sha256":h} for s,n,h in matches],
                  "doi":doi(selected), "query":event["query"], "selected_title":selected["title"],
                  "score":event["score"], "final_cited":key in cited}
        record["exact_query"] = query_normal(record["query"]) == query_normal(record["selected_title"])
        bound.append(record)
        by_key[key].append((record, selected))
    require(set(by_key) == set(mapping), "Citation map contains records with no selected receipt")
    duplicates = defaultdict(set)
    for key, records in by_key.items():
        for record, selected in records:
            kind, fields = entries[key]
            ji = selected.get("journal") or {}
            expected = {"journal" if ji.get("name") else "booktitle": escaped(ji.get("name") or selected.get("venue") or "arXiv")}
            expected.update({k:escaped(ji[k]) for k in ("volume","pages") if ji.get(k)})
            require(kind == ("article" if ji.get("name") else "inproceedings"), f"Entry type mismatch: {key}")
            require({k:v for k,v in fields.items() if k not in ("title","author","year")} == expected, f"Venue/volume/pages mismatch: {key}")
            if record["doi"]:
                duplicates[record["doi"]].add(key)
            if not record["exact_query"]:
                warnings.append({**record, "separate_exact_query":any(x["exact_query"] for x,_ in records)})
    return {"valid":True, "run":root.name, "records":len(mapping), "receipt_hashes":len(receipt_names),
            "selected_receipts":len(selections), "successful_raw_lineage":len(bound), "response_statuses":dict(sorted(provider_count.items())),
            "ambiguous_raw_lineage":sum(len(r["matching_prior_responses"])>1 for r in bound),
            "final_candidate":candidate,"final_pdf_sha256":digest(final_pdf), "final_cited_keys":sorted(cited),
            "nonexact_queries":warnings, "duplicate_doi_keys":{k:sorted(v) for k,v in duplicates.items() if len(v)>1},
            "lineage":bound}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run",type=Path)
    mode.add_argument("--library",type=Path)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--strict-query",action="store_true",help="Exit 2 for review required, not established invalid citation")
    args=parser.parse_args()
    try:
        if args.run:
            report=audit_run(args.run.resolve())
        else:
            mapping,_=library(args.library.resolve())
            report={"valid":True,"records":len(mapping)}
        result=0
        if args.strict_query and (report.get("nonexact_queries") or report.get("duplicate_doi_keys")):
            result=2
    except (ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
        report={"valid":False,"error":str(exc)}
        result=1
    encoded=json.dumps(report,ensure_ascii=False,indent=2,sort_keys=True)+"\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as f:
            f.write(encoded)
    else:
        sys.stdout.write(encoded)
    return result
