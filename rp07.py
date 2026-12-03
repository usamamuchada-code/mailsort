"""
RP07 pack (v47a) – a client stopped paying for our address: ask Companies House to move them to the default address.

Lives under the Company forms tab. Loaded by chforms.register(app) – app.py is not touched.

  /forms/rp07                     -> one company: number -> Look up -> check -> Create pack
                                     many companies: paste numbers -> packs made from the client database
  /forms/rp07/lookup?number=...   -> JSON: register details, who uses our address, client record, warnings
  /forms/rp07/generate   (POST)   -> builds the pack (job stored with the other Company forms jobs)
  /forms/rp07/bulk       (POST)   -> builds packs for a list of numbers
  /forms/rp07/job/<job>           -> preview, download, postage & tracking, outcome, "check the register now"
  /forms/rp07/settings            -> our applicant details + standing evidence (lease / rental agreement …)

What goes in a pack (one combined PDF to print or upload, plus each document on its own):
  1. Cover letter to Companies House (our letterhead)
  2. RP07 – Apply to change an address (v3.0), filled
  3. Certificate of Service Termination (same letterhead as the AD01 proof-of-address letter):
     service start, expiry, not renewed, permission withdrawn
  4. Standing evidence ticked in Settings – our lease / rental agreement, utility bill …
  5. Anything uploaded for this company (signed service agreement, termination email, …)

Postage & tracking use the Company forms routes (/forms/job/<job>/slip …), so tracking slips are read the same way.
Template needed: chforms_templates/RP07.pdf (Companies House RP07 v3.0, 03/24).
"""
from __future__ import annotations

import datetime as dt, difflib, io, json, os, re, uuid
from pathlib import Path

from flask import Blueprint, abort, flash, jsonify, redirect, render_template_string, request, send_file, session

import chforms as cf

bp = Blueprint("rp07", __name__)

OUT = cf.OUT                                   # jobs live next to the other Company forms jobs
SETTINGS_FILE = OUT / "rp07_settings.json"
LOG_FILE = OUT / "rp07_log.json"
EVID_DIR = OUT / "rp07_evidence"
TPL = cf.TPL_DIR / "RP07.pdf"
MATCH = (os.environ.get("RP07_ADDRESS_MATCH") or "greatorex").lower()   # how we recognise our address
CH_POST = ["Companies House", "Crown Way", "Cardiff", "CF14 3UZ"]       # all paper post goes to Cardiff (since 03/2024)
STATUSES = ["Prepared", "Posted", "Uploaded online", "Companies House asked for more", "Address defaulted",
            "Rejected", "Client renewed – withdrawn"]

DEFAULTS = {
    "corp_name": "STARTITUP GLOBAL LTD",
    "building": "SIU Offices, 4-6", "street": "Greatorex Street", "town": "London", "county": "",
    "postcode": "E1 5NF", "country": "United Kingdom", "email": "info@startitup.global", "phone": "03333 356755",
    "auth_name": "MUHAMMAD USAMA", "contact_name": "Muhammad Usama",
    "leaseholder": "Startitup Global Ltd",
    "letterhead": "Startitup Global Ltd T/A SIU Offices",   # top-right of the letterhead
    "our_address": "4-6 Greatorex Street, London E1 5NF",
    "evidence": [],      # [{"id", "label", "file", "default": bool, "added"}]
}


# ----------------------------------------------------------------------------- settings

def load_settings() -> dict:
    s = json.loads(json.dumps(DEFAULTS))
    try:
        s.update(json.loads(SETTINGS_FILE.read_text()))
    except Exception:
        pass
    return s


def save_settings(s: dict):
    OUT.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s, indent=1))


def _staff() -> str:
    return session.get("user") or os.environ.get("MAILSORT_USER", "admin")


# ----------------------------------------------------------------------------- helpers

def ours(text: str) -> bool:
    return MATCH in (text or "").lower()


def addr_str(a: dict | None) -> str:
    a = a or {}
    return ", ".join(v for v in [a.get(k, "") for k in ("care_of", "premises", "address_line_1", "address_line_2",
                                                         "locality", "region", "postal_code", "country")] if v)


def is_default_address(a: dict | None) -> bool:
    s = addr_str(a).lower()
    return "default address" in s or "po box 4385" in s or "po box 24238" in s or "po box 2381" in s


def uk(d: dt.date | None) -> str:
    return d.strftime("%d/%m/%Y") if d else ""


def long_date(d: dt.date | None) -> str:
    return f"{d.day:02d}{cf._suffix(d.day)} {cf._MONTHS[d.month - 1]} {d.year}" if d else ""


def iso(s) -> dt.date | None:
    try:
        return dt.date.fromisoformat((s or "").strip())
    except ValueError:
        return None


def _people_name(name: str) -> str:
    fore, sur = cf.split_officer_name(name or "")
    return f"{fore} {sur}".strip()


def find_client(company_name: str) -> dict | None:
    """Client database row for this company (exact normalised name, else close match ≥ 0.93)."""
    import mailsort as ms
    path = cf.DATA / "clients.csv"
    if not path.exists():
        return None
    try:
        rows = ms.load_clients(path)
    except Exception:
        return None
    want = ms.normalise_name(company_name)
    if not want:
        return None
    best, score = None, 0.0
    for r in rows:
        if r.get("_norm") == want:
            return r
        sc = difflib.SequenceMatcher(None, want, r.get("_norm") or "").ratio()
        if sc > score:
            best, score = r, sc
    return best if score >= 0.93 else None


def lookup(number: str) -> dict:
    """Register details + everything at our address + the client's service dates."""
    num = cf.norm_number(number)
    prof = cf._ch_get(f"/company/{num}")
    if not prof:
        return {"ok": False, "error": f"No company found on Companies House with number {num}."}
    ro = prof.get("registered_office_address") or {}
    res = {"ok": True, "number": prof.get("company_number", num), "name": prof.get("company_name", ""),
           "status": prof.get("company_status", ""), "jurisdiction": prof.get("jurisdiction", ""),
           "ro": addr_str(ro), "ro_ours": ours(addr_str(ro)), "ro_default": is_default_address(ro),
           "ro_fields": {"building": " ".join(x for x in [ro.get("premises", ""), ro.get("address_line_1", "")] if x),
                         "street": ro.get("address_line_2", ""), "town": ro.get("locality", ""),
                         "county": ro.get("region", ""), "postcode": ro.get("postal_code", "")},
           "people": [], "warnings": [], "client": None}
    # premises "Unit A80, SIU Offices" + line 1 "4-6 Greatorex Street" -> keep the street on its own line
    if ro.get("address_line_1") and not ro.get("address_line_2"):
        res["ro_fields"].update(building=ro.get("premises", "") or ro.get("address_line_1", ""),
                                street=ro.get("address_line_1", "") if ro.get("premises") else "")
    offs = cf._ch_get(f"/company/{num}/officers?items_per_page=100") or {}
    for o in offs.get("items", []):
        if o.get("resigned_on"):
            continue
        a = addr_str(o.get("address"))
        if ours(a):
            res["people"].append({"name": _people_name(o.get("name", "")), "role": (o.get("officer_role") or "").replace("-", " "),
                                  "address": a, "kind": "officer"})
    try:
        pscs = cf._ch_get(f"/company/{num}/persons-with-significant-control?items_per_page=100") or {}
    except RuntimeError:
        pscs = {}
        res["warnings"].append("The PSC list could not be read – check PSC service addresses by hand.")
    for p in pscs.get("items", []):
        if p.get("ceased_on") or p.get("ceased"):
            continue
        a = addr_str(p.get("address"))
        if ours(a) and "individual" in (p.get("kind") or ""):
            res["people"].append({"name": _people_name(p.get("name", "")).replace("MR ", "").replace("MRS ", "").replace("MS ", ""),
                                  "role": "PSC", "address": a, "kind": "psc"})
    c = find_client(res["name"])
    if c:
        res["client"] = {"client_id": c.get("client_id", ""), "company_name": c.get("company_name", ""),
                         "status": c.get("status", ""), "start_date": (cf_iso(c.get("start_date"))),
                         "expiry": c.get("_expiry") or "", "email": c.get("email", ""), "package": c.get("package", ""),
                         "reseller": c.get("reseller", ""), "siu": c.get("siu", "")}
    res["warnings"] += warnings_for(res)
    res["previous"] = [x for x in load_log() if x.get("number") == res["number"]][:5]
    return res


def cf_iso(s: str) -> str:
    import mailsort as ms
    d = ms.parse_date(s or "")
    return d.isoformat() if d else ""


def warnings_for(r: dict) -> list[str]:
    w = []
    if r.get("status") and r["status"] != "active":
        w.append(f"Company status on the register is '{r['status']}'.")
    if r.get("ro_default"):
        w.append("The registered office is ALREADY the Companies House default address.")
    if not r.get("ro_ours") and not r.get("people"):
        w.append("Our address is not on the register for this company (registered office or any service address) – nothing to change.")
    c = r.get("client")
    if not c:
        w.append("Company not found in the client database – type the service start and expiry dates by hand.")
    else:
        exp = iso(c.get("expiry"))
        if (c.get("status") or "").lower() == "active" and (not exp or exp > dt.date.today()):
            w.append(f"Client is ACTIVE in the database{(' until ' + uk(exp)) if exp else ''} – do not send an RP07 for a paying client.")
    return w


def uses_text(use_ro: bool, people: list[dict]) -> str:
    parts = []
    if use_ro:
        parts.append("the registered office address")
    for p in people:
        role = "PSC" if p["role"].upper() == "PSC" else p["role"]
        parts.append(f"the correspondence (service) address of {role} {p['name']}")
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return parts[0] if parts else ""


def build_reason(s: dict, *, company: str, number: str, start, expiry, withdrawn, notice, use_ro, people, enclosures) -> str:
    t = (f"{s['leaseholder']} is the leaseholder of {s['our_address']} and provides virtual office and registered "
         f"office address services there. {company.upper()} ({number}) was allowed to use our address under a "
         f"service agreement which started on {uk(start) or '[start date]'} and expired on {uk(expiry) or '[expiry date]'}. "
         f"The company did not renew the service, so its permission to use our address ended on "
         f"{uk(withdrawn) or '[date]'}.")
    if notice:
        t += f" We told the company on {uk(notice)} that the service had ended and asked it to change its address."
    t += (f" The company has not changed its address. Our address is still shown on the register as "
          f"{uses_text(use_ro, people)}. The company and the person(s) named are no longer entitled to use it, and "
          f"we ask the registrar to change these addresses to the default address.")
    if enclosures:
        t += " Enclosed: " + "; ".join(enclosures) + "."
    return t


# ----------------------------------------------------------------------------- documents

def _xml_replace_para(xml: str, starts: str, newfn) -> tuple[str, bool]:
    hit = [False]

    def para(m):
        p = m.group(0)
        if not hit[0] and cf._ptext(p).replace("’", "'").strip().startswith(starts):
            hit[0] = True
            return newfn(p)
        return p
    return re.sub(r"<w:p[ >].*?</w:p>", para, xml, flags=re.S), hit[0]


def certificate_docx(*, issued, company, number, lines, start, expiry, withdrawn, account_id, s) -> bytes:
    """Certificate of Service Termination, made from the AD01 proof-of-address letter (same letterhead, QR, footer)."""
    import zipfile
    base = cf.fill_letter(cf.TPL_DIR / "Letter_Registered_Office.docx", issued=issued, company=company,
                          number=number, lines=lines, account_id=account_id)
    zin = zipfile.ZipFile(io.BytesIO(base))
    xml = zin.read("word/document.xml").decode("utf-8")
    holder = s["leaseholder"]

    def only_first(text):
        return lambda p: cf._set_texts(p, lambda j, o: text if j == 0 else "")
    steps = [
        ("Proof Of Registered Office Address", only_first("Certificate of Service Termination")),
        ("This document confirms", lambda p: cf._set_texts(p, lambda j, o: {
            0: "This certificate confirms that the client named below no longer has the permission of the leaseholder (",
            1: holder,
            2: ") to use the address below. The client's service was not renewed."}.get(j, ""))),
        ("Startitup UK Ltd T/A SIU Offices reserves", only_first(
            f"Permission to use this address has been withdrawn. {holder} has asked Companies House (form RP07) "
            f"to change the company's address to the Companies House default address.")),
    ]
    for starts, fn in steps:
        xml, ok = _xml_replace_para(xml, starts, fn)
        if not ok:
            raise RuntimeError(f"Letter template has changed – could not find '{starts}'.")
    # label "Registered Office Address:" -> "Address No Longer Authorised:" (text before the line break only)
    def relabel(p):
        k = p.find("<w:br/>")
        head = cf._set_texts(p[:k], lambda j, o: "Address No Longer Authorised:" if j == 0 else "")
        return head + p[k:]
    xml, _ = _xml_replace_para(xml, "Registered Office Address:", relabel)
    # letterhead (top right): "Startitup UK Ltd T/A SIU" is split over 11 runs -> our company name in the first run
    lh = (s.get("letterhead") or holder).strip()
    def head(p):
        # runs 0-11 = "Startitup UK Ltd T/A SIU ", run 12 starts "Offices 4-6 Greatorex Street"
        first = lh[:-len("Offices")] if lh.endswith("Offices") else lh + " "
        def fn(j, o):
            if j == 0:
                return first
            if j < 12:
                return ""
            if j == 12 and not lh.endswith("Offices"):
                return o.replace("Offices ", "", 1)
            return None
        return cf._set_texts(p, fn)
    xml, _ = _xml_replace_para(xml, "Startitup UK Ltd T/A SIU", head)
    # two extra label/value pairs, cloned from the "Company Name:" paragraph, placed after "Company Number"
    m = next((m for m in re.finditer(r"<w:p[ >].*?</w:p>", xml, re.S) if cf._ptext(m.group(0)).startswith("Company Name:")), None)
    if m:
        tmpl = m.group(0)

        def pair(label, value):
            p = re.sub(r'w14:paraId="[^"]*"', "", tmpl)
            k = p.find("<w:br/>")
            return (cf._set_texts(p[:k], lambda j, o: label if j == 0 else "")
                    + cf._set_texts(p[k:], lambda j, o: value if j == 0 else ""))
        extra = pair("Service Period (not renewed):",
                     f"{long_date(start)} to {long_date(expiry)} – permission withdrawn {long_date(withdrawn)}")
        n = next((m2 for m2 in re.finditer(r"<w:p[ >].*?</w:p>", xml, re.S) if "Company Number:" in cf._ptext(m2.group(0))), None)
        if n:
            xml = xml[:n.end()] + extra + xml[n.end():]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            zout.writestr(item, xml.encode("utf-8") if item.filename == "word/document.xml" else zin.read(item.filename))
    return out.getvalue()


def to_pdf(data: bytes, name: str) -> bytes:
    """Evidence files -> PDF (PDF as is, photos/scans converted, Word via LibreOffice)."""
    import pymupdf
    low = name.lower()
    if low.endswith(".pdf"):
        return data
    if low.endswith((".docx", ".doc")):
        pdf = cf.docx_to_pdf(data)
        if not pdf:
            raise RuntimeError(f"{name}: Word files need LibreOffice on the server – upload a PDF instead.")
        return pdf
    try:
        img = pymupdf.open(stream=data, filetype=low.rsplit(".", 1)[-1] if "." in low else None)
    except Exception:
        from PIL import Image                                   # HEIC/WEBP etc. -> PNG first
        im = Image.open(io.BytesIO(data)).convert("RGB")
        b = io.BytesIO(); im.save(b, "PNG")
        img = pymupdf.open(stream=b.getvalue(), filetype="png")
    pdf = pymupdf.open(stream=img.convert_to_pdf(), filetype="pdf")
    out = pymupdf.open()
    for pg in pdf:                                              # fit each image onto an A4 page
        a4 = out.new_page(width=595, height=842)
        r = pg.rect
        sc = min(555 / r.width, 802 / r.height, 1.5)
        w, h = r.width * sc, r.height * sc
        a4.show_pdf_page(pymupdf.Rect((595 - w) / 2, 20, (595 + w) / 2, 20 + h), pdf, pg.number)
    return out.tobytes(deflate=True)


def cover_letter(*, s, company, number, issued, enclosures, letterhead_pdf: bytes | None) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    pg = doc.new_page(width=595, height=842)
    y = 60
    if letterhead_pdf:                       # same letterhead as the certificate (top band of its page 1)
        src = pymupdf.open(stream=letterhead_pdf, filetype="pdf")
        band = pymupdf.Rect(0, 0, src[0].rect.width, 135)
        pg.show_pdf_page(pymupdf.Rect(0, 0, 595, 135 * 595 / src[0].rect.width), src, 0, clip=band)
        y = 160
    else:
        pg.insert_text((50, y), s["corp_name"], fontsize=13, fontname="hebo")
        y += 40

    def para(text, size=10.5, bold=False, gap=8):
        nonlocal y
        r = pymupdf.Rect(60, y, 535, 800)
        text = text.replace("–", "-").replace("’", "'").replace("“", '"').replace("”", '"')   # base-14 font: Latin-1 only
        rc = pg.insert_textbox(r, text, fontsize=size, fontname="hebo" if bold else "helv", lineheight=1.25)
        used = (r.height - rc) if rc >= 0 else r.height
        y += used + gap
    para("\n".join(CH_POST), gap=14)
    para(long_date(issued), gap=14)
    para(f"Re: RP07 – Application to change an address\n{company.upper()} – company number {number}", bold=True, gap=12)
    para("Dear Registrar,")
    para(f"Please find enclosed form RP07 for {company.upper()} ({number}). {s['leaseholder']} provided this company "
         f"with a registered office / correspondence address service at {s['our_address']}. The service has ended and "
         f"was not renewed, so the company no longer has permission to use our address. We ask you to change the "
         f"addresses shown in the form to the Companies House default address.")
    para("Enclosed:", bold=True, gap=2)
    para("\n".join(f"{i}. {e}" for i, e in enumerate(enclosures, 1)), gap=12)
    para(f"If you need anything else, please contact {s['contact_name']} at {s['email']}"
         + (f" or on {s['phone']}" if s.get("phone") else "") + ".", gap=18)
    para("Yours faithfully,", gap=30)
    para(f"{s['auth_name'].title()}\nFor and on behalf of {s['leaseholder']}")
    return doc.tobytes(deflate=True)


def merge(pdfs: list[bytes]) -> bytes:
    import pymupdf
    out = pymupdf.open()
    for b in pdfs:
        out.insert_pdf(pymupdf.open(stream=b, filetype="pdf"))
    return out.tobytes(deflate=True, garbage=3)


# ----------------------------------------------------------------------------- RP07 form
# Field names of Companies House RP07 v3.0 (03/24), checked against the official PDF:
#  p3 A1: 1 title, 2 forenames, 3 surname, 4/5 corporate name; A2: 6 building, 7/8 street, 9 town, 10 county,
#     19 country, 11-18 postcode boxes, 20 email
#  p4 A3: 21-28 company number boxes, 29/30 company name; B1: 31 building, 32/33 street, 34 town, 35 county,
#     36-43 postcode boxes (B1 "Yes/No" has no tick box – filling the address answers "No");
#     B2: Check Box 1 registered office, 2 service address, 3 principal office address
#  p5 C1: 44 reason (multi-line); C2: 45 name
#  p6 presenter: 46 contact, 47/48 company, 49/50/51 address, 52 town, 53 county, 54-61 postcode, 62 country, 63 DX, 64 phone
#  p7 continuation: 65 reason (multi-line) – page dropped when not needed

RP07_FIELDS = {"version": "3.0 (03/24)"}
REASON_SIZE = 9.5


def _tf(n):
    return f"Text Field {n}"


def _two_lines(text, width=42):
    return cf._split_name(text, width)


def _wrap(text: str, width: float, size: float) -> list[str]:
    import pymupdf
    out = []
    for para in text.split("\n"):
        line = ""
        for w in para.split(" "):
            t = (line + " " + w).strip()
            if pymupdf.get_text_length(t, "helv", size) <= width:
                line = t
            else:
                if line:
                    out.append(line)
                line = w
        out.append(line)
    return out


def split_reason(text: str) -> tuple[str, str]:
    """Part C1 box holds about 34 lines; the rest goes on the continuation page."""
    lines = _wrap(text, 292, REASON_SIZE)
    per = int(350 // (REASON_SIZE * 1.18))
    return "\n".join(lines[:per]), "\n".join(lines[per:])


def rp07_values(*, s, company, number, b_addr, use_ro, people, reason, auth) -> dict:
    v = {}
    c1, c2 = _two_lines(s["corp_name"])
    v.update({_tf(4): c1, _tf(5): c2, _tf(6): s["building"], _tf(7): s["street"], _tf(9): s["town"],
              _tf(10): s["county"], _tf(19): s["country"], _tf(20): s["email"]})
    v.update(cf._boxes(11, s["postcode"].replace(" ", " "), 8))
    v.update(cf._boxes(21, number, 8))
    n1, n2 = _two_lines(company)
    v.update({_tf(29): n1, _tf(30): n2})
    st1, st2 = _two_lines(b_addr.get("street", ""))
    v.update({_tf(31): b_addr.get("building", ""), _tf(32): st1, _tf(33): st2, _tf(34): b_addr.get("town", ""),
              _tf(35): b_addr.get("county", "")})
    v.update(cf._boxes(36, b_addr.get("postcode", ""), 8))
    v.update({"Check Box 1": bool(use_ro), "Check Box 2": bool(people), "Check Box 3": False})
    main, cont = split_reason(reason)
    v.update({_tf(44): main, _tf(65): cont, _tf(45): auth})
    p1, p2 = _two_lines(s["corp_name"], 34)
    v.update({_tf(46): s["contact_name"], _tf(47): p1, _tf(48): p2, _tf(49): s["building"], _tf(50): s["street"],
              _tf(51): "", _tf(52): s["town"], _tf(53): s["county"], _tf(62): s["country"], _tf(63): "",
              _tf(64): s.get("phone", "")})
    v.update(cf._boxes(54, s["postcode"], 8))
    return v


KEEP_CASE = {_tf(20), _tf(44), _tf(65)}          # email + reason keep their case (typescript)


def rp07_pdf(values: dict) -> bytes:
    import pymupdf
    if not TPL.exists():
        raise RuntimeError("chforms_templates/RP07.pdf is missing – upload the Companies House RP07 form (v3.0) to GitHub.")
    doc = pymupdf.open(TPL)
    for page in doc:
        for w in page.widgets():
            if w.field_name not in values:
                continue
            val = values[w.field_name]
            if w.field_type == pymupdf.PDF_WIDGET_TYPE_CHECKBOX:
                w.field_value = w.on_state() if val else "Off"
            else:
                val = str(val or "")
                w.field_value = val if w.field_name in KEEP_CASE else val.upper()
                if w.field_name in (_tf(44), _tf(65)):
                    w.text_fontsize = REASON_SIZE
                elif len(val) > 1 and w.rect.width > 40:
                    w.text_fontsize = 0
            w.update()
    if not values.get(_tf(65)) and doc.page_count == 7:
        doc.delete_page(6)                       # continuation page not needed
    return doc.tobytes(deflate=True)


# ----------------------------------------------------------------------------- building a pack

def make_pack(p: dict) -> tuple[str, list[str]]:
    """p: number, company, b_addr, use_ro, people[{name, role}], start, expiry, withdrawn, notice, issued,
    reason (blank = standard), evidence ids, extras [(name, bytes)], account_id, client, override, source.
    Returns (job, warnings)."""
    s = load_settings()
    num, company = p["number"], p["company"]
    job = uuid.uuid4().hex[:12]
    d = OUT / job
    d.mkdir(parents=True, exist_ok=True)
    files, warns, parts = [], [], []

    def save(fname, data, label, kind="pdf"):
        (d / fname).write_bytes(data)
        files.append({"file": fname, "kind": kind, "label": label})

    ev = [e for e in s["evidence"] if e["id"] in p.get("evidence", [])]
    enclosures = ["Form RP07", "Certificate of Service Termination"] + [e["label"] for e in ev] + \
                 [Path(n).stem.replace("_", " ") for n, _ in p.get("extras", [])]
    reason = (p.get("reason") or "").strip() or build_reason(
        s, company=company, number=num, start=p["start"], expiry=p["expiry"], withdrawn=p["withdrawn"],
        notice=p.get("notice"), use_ro=p["use_ro"], people=p["people"], enclosures=enclosures[1:])
    lines = [x for x in [p["b_addr"]["building"], p["b_addr"]["street"], p["b_addr"]["town"], p["b_addr"]["postcode"]] if x][:4]
    lines += [""] * (4 - len(lines))

    cert_docx = certificate_docx(issued=p["issued"], company=company, number=num, lines=lines, start=p["start"],
                                 expiry=p["expiry"], withdrawn=p["withdrawn"], account_id=p.get("account_id", ""), s=s)
    cert = cf.docx_to_pdf(cert_docx)
    rp = rp07_pdf(rp07_values(s=s, company=company, number=num, b_addr=p["b_addr"], use_ro=p["use_ro"],
                              people=p["people"], reason=reason, auth=s["auth_name"]))
    cover = cover_letter(s=s, company=company, number=num, issued=p["issued"], enclosures=enclosures, letterhead_pdf=cert)
    save(f"{num}_1_Cover_letter.pdf", cover, "Cover letter to Companies House"); parts.append(cover)
    save(f"{num}_2_RP07.pdf", rp, "RP07 – Apply to change an address"); parts.append(rp)
    if cert:
        save(f"{num}_3_Certificate_of_Service_Termination.pdf", cert, "Certificate of Service Termination"); parts.append(cert)
    else:
        save(f"{num}_3_Certificate_of_Service_Termination.docx", cert_docx, "Certificate of Service Termination (Word)", "docx")
        warns.append("PDF conversion is not available, so the certificate is in Word format and is NOT in the combined pack.")
    k = 4
    for e in ev:
        src = EVID_DIR / e["file"]
        if not src.exists():
            warns.append(f"Evidence file '{e['label']}' is missing from Settings – not included.")
            continue
        b = to_pdf(src.read_bytes(), e["file"])
        save(f"{num}_{k}_{cf._safe(e['label'])}.pdf", b, e["label"]); parts.append(b); k += 1
    for n, raw in p.get("extras", []):
        try:
            b = to_pdf(raw, n)
        except Exception as ex:
            warns.append(f"{n}: {ex}")
            continue
        save(f"{num}_{k}_{cf._safe(Path(n).stem)}.pdf", b, Path(n).stem.replace("_", " ")); parts.append(b); k += 1
    pack = merge(parts)
    files.insert(0, {"file": f"{num}_RP07_PACK_{cf._safe(company)}.pdf", "kind": "pdf",
                     "label": "★ Complete pack – print & post, or upload to Companies House"})
    (d / files[0]["file"]).write_bytes(pack)

    meta = {"job": job, "kind": "rp07", "when": dt.datetime.now().isoformat(timespec="seconds"), "number": num,
            "company": company, "staff": _staff(), "files": files, "shipments": [], "docs": ["rp07"],
            "portal_ref": p.get("source", ""), "unit": "", "address": {}, "letter_lines": lines,
            "rp07": {"use_ro": p["use_ro"], "people": p["people"], "b_addr": p["b_addr"],
                     "start": p["start"].isoformat(), "expiry": p["expiry"].isoformat(),
                     "withdrawn": p["withdrawn"].isoformat(), "notice": p["notice"].isoformat() if p.get("notice") else "",
                     "issued": p["issued"].isoformat(), "reason": reason, "enclosures": enclosures,
                     "client": p.get("client"), "override": bool(p.get("override")), "status": "Prepared",
                     "history": [{"when": dt.datetime.now().isoformat(timespec="seconds"), "staff": _staff(),
                                  "status": "Prepared", "note": ""}], "checks": []}}
    (d / "job.json").write_text(json.dumps(meta, indent=1))
    append_log({"job": job, "when": meta["when"], "number": num, "company": company, "staff": meta["staff"],
                "status": "Prepared", "nfiles": len(files)})
    return job, warns


# ----------------------------------------------------------------------------- log

def load_log() -> list:
    try:
        return json.loads(LOG_FILE.read_text())
    except Exception:
        return []


def append_log(e: dict):
    with cf._LOCK:
        log = load_log()
        log.insert(0, e)
        OUT.mkdir(parents=True, exist_ok=True)
        LOG_FILE.write_text(json.dumps(log[:3000], indent=1))


def update_log(job: str, **kw):
    with cf._LOCK:
        log = load_log()
        for e in log:
            if e.get("job") == job:
                e.update(kw)
        LOG_FILE.write_text(json.dumps(log, indent=1))


def _meta(job):
    d = cf._job_dir(job)
    m = json.loads((d / "job.json").read_text())
    if m.get("kind") != "rp07":
        abort(404)
    return d, m


def _tracking(m) -> str:
    sh = [x for x in m.get("shipments", []) if x.get("tracking_no")]
    return sh[-1]["tracking_no"] if sh else ""


# ----------------------------------------------------------------------------- routes

@bp.get("/forms/rp07")
def home():
    s = load_settings()
    log = load_log()[:60]
    return render_template_string(PAGE, s=s, log=log, has_tpl=TPL.exists(), mapped=bool(RP07_FIELDS),
                                  has_key=bool(os.environ.get("CH_API_KEY", "").strip()),
                                  today=dt.date.today().isoformat(), statuses=STATUSES)


@bp.get("/forms/rp07/lookup")
def r_lookup():
    num = cf.norm_number(request.args.get("number", ""))
    if not re.fullmatch(r"[A-Z0-9]{8}", num):
        return jsonify(ok=False, error="A company number has 8 characters, e.g. 16016243 or SC123456.")
    try:
        return jsonify(lookup(num))
    except RuntimeError as ex:
        return jsonify(ok=False, error=str(ex))


def _form_people(f) -> list[dict]:
    out = []
    for i in range(60):
        if f.get(f"p_sel_{i}") and (f.get(f"p_name_{i}") or "").strip():
            out.append({"name": f[f"p_name_{i}"].strip().upper(), "role": (f.get(f"p_role_{i}") or "director").strip()})
    return out


@bp.post("/forms/rp07/reason")
def r_reason():
    f = request.form
    s = load_settings()
    ev = [e["label"] for e in s["evidence"] if f.get("ev_" + e["id"])]
    txt = build_reason(s, company=f.get("company_name", ""), number=cf.norm_number(f.get("number", "")),
                       start=iso(f.get("start_date")), expiry=iso(f.get("expiry_date")), withdrawn=iso(f.get("withdrawn_date")),
                       notice=iso(f.get("notice_date")), use_ro=bool(f.get("use_ro")), people=_form_people(f),
                       enclosures=["Certificate of Service Termination"] + ev)
    return jsonify(reason=txt)


@bp.post("/forms/rp07/generate")
def r_generate():
    f = request.form
    num = cf.norm_number(f.get("number", ""))
    company = (f.get("company_name") or "").strip()
    people = _form_people(f)
    use_ro = bool(f.get("use_ro"))
    dates = {k: iso(f.get(k)) for k in ("start_date", "expiry_date", "withdrawn_date", "notice_date", "issue_date")}
    b_addr = {k: (f.get("b_" + k) or "").strip() for k in ("building", "street", "town", "county", "postcode")}
    errs = []
    if not re.fullmatch(r"[A-Z0-9]{8}", num):
        errs.append("Enter a valid 8-character company number.")
    if not company:
        errs.append("Company name is missing – press Look up first.")
    if not use_ro and not people:
        errs.append("Tick the registered office and/or at least one person whose service address is ours.")
    for k, lab in (("start_date", "service start"), ("expiry_date", "service expiry"), ("withdrawn_date", "permission withdrawn")):
        if not dates[k]:
            errs.append(f"Enter the {lab} date.")
    if dates["expiry_date"] and dates["expiry_date"] > dt.date.today() and not f.get("override"):
        errs.append("The service expiry date is in the future – tick the override box if the service really has ended early.")
    if f.get("client_active") == "1" and not f.get("override"):
        errs.append("This client is ACTIVE in the client database. Tick the override box only if they have really left.")
    if not b_addr["building"] or not b_addr["postcode"]:
        errs.append("The address as shown on the register needs at least the first line and the postcode.")
    if errs:
        for e in errs:
            flash("⚠ " + e)
        return redirect("/forms/rp07")
    extras = [(u.filename, u.read()) for u in request.files.getlist("extra") if u and u.filename]
    try:
        client = json.loads(f.get("client_json") or "null")
    except ValueError:
        client = None
    try:
        job, warns = make_pack({
            "number": num, "company": company, "b_addr": b_addr, "use_ro": use_ro, "people": people,
            "start": dates["start_date"], "expiry": dates["expiry_date"], "withdrawn": dates["withdrawn_date"],
            "notice": dates["notice_date"], "issued": dates["issue_date"] or dt.date.today(),
            "reason": f.get("reason", ""), "evidence": [k[3:] for k in f if k.startswith("ev_")], "extras": extras,
            "account_id": (f.get("account_id") or "").strip(), "client": client, "override": bool(f.get("override")),
            "source": "single"})
    except Exception as ex:
        flash(f"⚠ Could not create the pack: {ex}")
        return redirect("/forms/rp07")
    for w in warns:
        flash("⚠ " + w)
    flash("✔ RP07 pack created – check every page before posting or uploading.")
    return redirect(f"/forms/rp07/job/{job}")


@bp.post("/forms/rp07/bulk")
def r_bulk():
    """Many companies at once: everything comes from the register + client database; anything unclear is skipped."""
    s = load_settings()
    nums = [cf.norm_number(x) for x in re.split(r"[\s,;]+", request.form.get("numbers", "")) if x.strip()]
    nums = list(dict.fromkeys(n for n in nums if n))[:40]
    evidence = [e["id"] for e in s["evidence"] if e.get("default")]
    results = []
    for num in nums:
        row = {"number": num, "company": "", "job": "", "result": ""}
        try:
            if not re.fullmatch(r"[A-Z0-9]{8}", num):
                raise ValueError("not a valid company number")
            r = lookup(num)
            if not r.get("ok"):
                raise ValueError(r.get("error"))
            row["company"] = r["name"]
            c = r.get("client")
            if not c:
                raise ValueError("not in the client database – do this one on its own")
            exp, start = iso(c.get("expiry")), iso(c.get("start_date"))
            if not exp or not start:
                raise ValueError("no service start date in the client database")
            if exp > dt.date.today() or (c.get("status") or "").lower() == "active":
                raise ValueError(f"client is still active (expires {uk(exp)})")
            if r["ro_default"] and not r["people"]:
                raise ValueError("already on the default address")
            if not r["ro_ours"] and not r["people"]:
                raise ValueError("our address is not on the register")
            if [x for x in load_log() if x.get("number") == num and x.get("status") not in ("Rejected", "Client renewed – withdrawn")]:
                raise ValueError("an RP07 pack already exists – open it from the list")
            job, warns = make_pack({
                "number": r["number"], "company": r["name"], "b_addr": r["ro_fields"], "use_ro": r["ro_ours"] and not r["ro_default"],
                "people": [{"name": p["name"], "role": p["role"]} for p in r["people"]], "start": start, "expiry": exp,
                "withdrawn": exp, "notice": None, "issued": dt.date.today(), "reason": "", "evidence": evidence,
                "extras": [], "account_id": c.get("client_id", ""), "client": c, "override": False, "source": "bulk"})
            row.update(job=job, result="✔ pack created" + (" – " + "; ".join(warns) if warns else ""))
        except Exception as ex:
            row["result"] = f"skipped – {ex}"
        results.append(row)
    return render_template_string(BULK_PAGE, results=results)


@bp.get("/forms/rp07/job/<job>")
def r_job(job):
    d, m = _meta(job)
    tr = _tracking(m)
    if tr and not any(x.get("job") == job and x.get("tracking") == tr for x in load_log()):
        update_log(job, tracking=tr)                   # tracking added on the shared postage card
    return render_template_string(JOB_PAGE, m=m, r=m["rp07"], ship_to=cf.SHIP_TO, track_url=cf._track_url,
                                  ch_post=CH_POST, statuses=STATUSES)


@bp.post("/forms/rp07/job/<job>/status")
def r_status(job):
    d, m = _meta(job)
    st = request.form.get("status")
    if st not in STATUSES:
        abort(400)
    with cf._LOCK:
        m = json.loads((d / "job.json").read_text())
        m["rp07"]["status"] = st
        m["rp07"].setdefault("history", []).append({"when": dt.datetime.now().isoformat(timespec="seconds"),
                                                    "staff": _staff(), "status": st,
                                                    "note": (request.form.get("note") or "").strip()})
        (d / "job.json").write_text(json.dumps(m, indent=1))
    update_log(job, status=st, tracking=_tracking(m))
    flash(f"✔ Status saved: {st}")
    return redirect(f"/forms/rp07/job/{job}")


def check_register(job) -> str:
    d, m = _meta(job)
    prof = cf._ch_get(f"/company/{m['number']}") or {}
    ro = prof.get("registered_office_address") or {}
    if is_default_address(ro):
        res = "Registered office is now the Companies House default address"
    elif ours(addr_str(ro)):
        res = "Still our address"
    else:
        res = "Company moved to another address: " + addr_str(ro)
    with cf._LOCK:
        m = json.loads((d / "job.json").read_text())
        m["rp07"].setdefault("checks", []).append({"when": dt.datetime.now().isoformat(timespec="seconds"), "result": res})
        if is_default_address(ro) and m["rp07"].get("status") not in ("Address defaulted",):
            m["rp07"]["status"] = "Address defaulted"
            m["rp07"].setdefault("history", []).append({"when": dt.datetime.now().isoformat(timespec="seconds"),
                                                        "staff": "register check", "status": "Address defaulted", "note": ""})
        (d / "job.json").write_text(json.dumps(m, indent=1))
    update_log(job, status=m["rp07"]["status"], checked=res)
    return res


@bp.post("/forms/rp07/job/<job>/check")
def r_check(job):
    try:
        flash("Register check: " + check_register(job))
    except RuntimeError as ex:
        flash(f"⚠ {ex}")
    return redirect(f"/forms/rp07/job/{job}")


@bp.post("/forms/rp07/check_all")
def r_check_all():
    n, out = 0, []
    for e in load_log():
        if e.get("status") in ("Posted", "Uploaded online", "Companies House asked for more") and n < 40:
            n += 1
            try:
                out.append(f"{e['company']}: {check_register(e['job'])}")
            except Exception as ex:
                out.append(f"{e['company']}: {ex}")
    flash(f"Checked {n} open RP07 application(s)." + ("  " + " | ".join(out) if out else ""))
    return redirect("/forms/rp07#list")


# ----- settings

@bp.get("/forms/rp07/settings")
def r_settings():
    return render_template_string(SETTINGS_PAGE, s=load_settings())


@bp.post("/forms/rp07/settings")
def r_settings_save():
    s = load_settings()
    f = request.form
    for k in ("corp_name", "building", "street", "town", "county", "postcode", "country", "email", "phone",
              "auth_name", "contact_name", "leaseholder", "letterhead", "our_address"):
        if k in f:
            s[k] = f[k].strip()
    s["corp_name"], s["auth_name"] = s["corp_name"].upper(), s["auth_name"].upper()
    for e in s["evidence"]:
        e["default"] = bool(f.get("def_" + e["id"]))
        e["label"] = (f.get("lab_" + e["id"]) or e["label"]).strip()
    up = request.files.get("file")
    if up and up.filename:
        if not re.search(r"\.(pdf|png|jpe?g|heic|webp|docx)$", up.filename, re.I):
            flash("⚠ Upload a PDF, photo or Word file.")
            return redirect("/forms/rp07/settings")
        EVID_DIR.mkdir(parents=True, exist_ok=True)
        eid = uuid.uuid4().hex[:8]
        fn = f"{eid}_{cf._safe(Path(up.filename).stem)}{Path(up.filename).suffix.lower()}"
        (EVID_DIR / fn).write_bytes(up.read())
        s["evidence"].append({"id": eid, "label": (f.get("new_label") or Path(up.filename).stem).strip(), "file": fn,
                              "default": True, "added": dt.date.today().isoformat(), "by": _staff()})
    save_settings(s)
    flash("✔ Settings saved.")
    return redirect("/forms/rp07/settings")


@bp.post("/forms/rp07/settings/remove/<eid>")
def r_settings_remove(eid):
    s = load_settings()
    keep = []
    for e in s["evidence"]:
        if e["id"] == eid:
            (EVID_DIR / e["file"]).unlink(missing_ok=True)
        else:
            keep.append(e)
    s["evidence"] = keep
    save_settings(s)
    flash("Evidence file removed.")
    return redirect("/forms/rp07/settings")


@bp.get("/forms/rp07/settings/file/<eid>")
def r_settings_file(eid):
    import tracking
    e = next((e for e in load_settings()["evidence"] if e["id"] == eid), None)
    if not e or not (EVID_DIR / e["file"]).exists():
        abort(404)
    return send_file(EVID_DIR / e["file"], mimetype=tracking.mimetype(e["file"]))


def register(app):
    OUT.mkdir(parents=True, exist_ok=True)
    app.register_blueprint(bp)


# ----------------------------------------------------------------------------- pages

PAGE = r"""{% extends "base" %}{% block body %}
<style>
.fgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:4px 18px}
input[type=date],select,textarea{width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:6px;font-size:14px;font-family:inherit;box-sizing:border-box}
.tick{display:flex;gap:10px;align-items:flex-start;font-weight:600;font-size:14px;margin:8px 0;cursor:pointer}
.tick input{margin-top:3px;width:16px;height:16px}
.ok{background:#e8f7ee;border:1px solid #86efac;padding:10px 14px;border-radius:8px;margin:10px 0}
.bad{background:#fee2e2;border:1px solid #fca5a5;color:#991b1b;padding:10px 14px;border-radius:8px;margin:10px 0}
.warn{background:#fef3c7;border:1px solid #fcd34d;color:#78350f;padding:10px 14px;border-radius:8px;margin:10px 0}
.step{display:inline-flex;width:24px;height:24px;border-radius:50%;background:#111;color:#fff;font-size:13px;align-items:center;justify-content:center;margin-right:8px}
.hide{display:none}
</style>
<div class="card"><h1>RP07 pack – client left, move them to the default address</h1>
<p class="muted">For customers who did not renew. Type the company number: the system reads the register and the client
database and makes one pack – cover letter, RP07, Certificate of Service Termination, our lease / evidence. Print and post it
(then add the tracking slip), or upload the pack on Companies House "Upload a document".
<a href="/forms">← Company forms</a> · <a href="/forms/rp07/settings">RP07 settings &amp; evidence ({{ s.evidence|length }})</a></p>
{% if not has_tpl %}<div class="bad">RP07.pdf is missing from the <b>chforms_templates</b> folder on GitHub.</div>
{% elif not mapped %}<div class="bad">RP07 field map not set – packs cannot be made yet.</div>{% endif %}
{% if not s.evidence %}<div class="warn">No standing evidence yet. Companies House asks for proof that the address is ours – add
the lease / rental agreement once in <a href="/forms/rp07/settings">RP07 settings</a> and it is added to every pack.</div>{% endif %}
{% if not has_key %}<div class="bad">CH_API_KEY is not set – look-up is off.</div>{% endif %}
</div>

<form method="post" action="/forms/rp07/generate" id="ff" enctype="multipart/form-data" onsubmit="return beforeSubmit()">
<input type="hidden" name="client_json" id="client_json"><input type="hidden" name="client_active" id="client_active">
<div class="card"><h2><span class="step">1</span>Company</h2>
<div style="display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap">
 <div style="flex:0 0 220px"><label>Company number</label><input type="text" name="number" id="num" placeholder="e.g. 16016243" autocomplete="off"></div>
 <button type="button" class="btn" onclick="lookup()" id="lkbtn">Look up</button></div>
<div id="lkres"></div>
</div>

<div id="rest" class="hide">
<div class="card"><h2><span class="step">2</span>Service dates</h2>
<div class="fgrid">
 <div><label>Service start</label><input type="date" name="start_date" id="d_start"></div>
 <div><label>Service expiry</label><input type="date" name="expiry_date" id="d_exp"></div>
 <div><label>Permission withdrawn on</label><input type="date" name="withdrawn_date" id="d_wd"></div>
 <div><label>We told the client on <span class="muted">(optional)</span></label><input type="date" name="notice_date" id="d_notice"></div>
 <div><label>Date issued</label><input type="date" name="issue_date" value="{{today}}"></div>
 <div><label>Client Account ID <span class="muted">(optional)</span></label><input type="text" name="account_id" id="acct"></div>
</div>
<label class="tick" id="ovbox"><input type="checkbox" name="override" value="1"> Override: the client has really left even though the database shows them as active / not expired.</label>
</div>

<div class="card"><h2><span class="step">3</span>Our address on the register</h2>
<label class="tick"><input type="checkbox" name="use_ro" value="1" id="use_ro"> Registered office address</label>
<div class="fgrid">
 <div><label>Address line 1 (as on the register)</label><input type="text" name="b_building" id="b_building"></div>
 <div><label>Street</label><input type="text" name="b_street" id="b_street"></div>
 <div><label>Post town</label><input type="text" name="b_town" id="b_town"></div>
 <div><label>County</label><input type="text" name="b_county" id="b_county"></div>
 <div><label>Postcode</label><input type="text" name="b_postcode" id="b_postcode"></div>
</div>
<p style="margin:14px 0 4px"><b>Service (correspondence) addresses at our address</b> <span class="muted">– found on the register; untick anyone who should stay</span></p>
<table id="ppl"><tr><th></th><th>Name</th><th>Role</th></tr></table>
<button type="button" class="btn small secondary" onclick="addP({name:'',role:'director'})">+ Add a person</button>
</div>

<div class="card"><h2><span class="step">4</span>Evidence</h2>
{% for e in s.evidence %}<label class="tick"><input type="checkbox" name="ev_{{e.id}}" value="1" {% if e.default %}checked{% endif %}> {{e.label}}</label>{% endfor %}
{% if not s.evidence %}<p class="muted">None in settings.</p>{% endif %}
<label>Extra documents for this company <span class="muted">(signed service agreement, termination email … PDF or photo)</span></label>
<input type="file" name="extra" multiple accept="application/pdf,image/*,.docx">
</div>

<div class="card"><h2><span class="step">5</span>Reason (RP07 part C1)</h2>
<p class="muted" style="margin-top:0">Standard wording is built from the details above. Press Rebuild after changing dates or people; edit only if needed.</p>
<textarea name="reason" id="reason" rows="7"></textarea>
<div class="btnrow" style="margin-top:8px"><button type="button" class="btn small secondary" onclick="rebuild()">Rebuild wording</button></div>
<div style="margin-top:18px"><button class="btn" type="submit">Create RP07 pack</button></div>
</div>
</div>
</form>

<div class="card"><h2>Many companies at once</h2>
<p class="muted">Paste company numbers (one per line or comma separated, up to 40). A pack is made only when the client database
shows the service has expired and the client is not active, our address is on the register, and no open RP07 exists.
Everything else is skipped with the reason. Evidence ticked "add by default" in settings is included.</p>
<form method="post" action="/forms/rp07/bulk" onsubmit="return confirm('Create RP07 packs for these companies?')">
<textarea name="numbers" rows="4" placeholder="16016243&#10;15522331"></textarea>
<div style="margin-top:8px"><button class="btn" type="submit">Create packs</button></div></form></div>

<div class="card" id="list"><h2 style="display:flex;justify-content:space-between;align-items:center">RP07 packs
<form method="post" action="/forms/rp07/check_all" style="margin:0"><button class="btn small secondary">Check register for all posted / uploaded</button></form></h2>
{% if log %}<table><tr><th>Created</th><th>Company</th><th>Status</th><th>Tracking</th><th>Last register check</th><th>By</th><th></th></tr>
{% for x in log %}<tr><td>{{x.when|ukdate}}</td><td>{{x.company}}<br><span class="muted">{{x.number}}</span></td>
<td><span class="pill {{'active' if x.status=='Address defaulted' else 'hold'}}">{{x.status}}</span></td>
<td style="font-family:ui-monospace,Menlo,monospace;font-size:12px">{{x.tracking or '—'}}</td><td class="muted" style="font-size:12px">{{x.checked or '—'}}</td><td>{{x.staff}}</td>
<td><a class="btn small secondary" href="/forms/rp07/job/{{x.job}}">Open</a></td></tr>{% endfor %}</table>
{% else %}<p class="muted">No RP07 packs yet.</p>{% endif %}</div>

<script>
var pn = 0, CLIENT = null;
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;')}
function addP(p){
  var i = pn++, tr = document.createElement('tr');
  tr.innerHTML = '<td><input type="checkbox" name="p_sel_'+i+'" value="1" checked style="width:16px;height:16px"></td>'
   + '<td><input type="text" name="p_name_'+i+'" value="'+esc(p.name)+'"></td>'
   + '<td><select name="p_role_'+i+'">'+['director','secretary','PSC','member','designated member'].map(function(r){
        return '<option'+(r.toLowerCase()==String(p.role).toLowerCase()?' selected':'')+'>'+r+'</option>'}).join('')+'</select></td>';
  document.getElementById('ppl').appendChild(tr);
}
function setv(id, v){ document.getElementById(id).value = v || '' }
function lookup(){
  var num = document.getElementById('num').value.trim(), box = document.getElementById('lkres');
  if(!num){ alert('Type the company number'); return }
  box.innerHTML = '<p class="muted">Looking up…</p>';
  fetch('/forms/rp07/lookup?number='+encodeURIComponent(num)).then(function(r){return r.json()}).then(function(r){
    if(!r.ok){ box.innerHTML = '<div class="bad">'+esc(r.error)+'</div>'; return }
    var h = '<div class="ok"><b>'+esc(r.name)+'</b> ('+esc(r.number)+') – '+esc(r.status)+'<br>Registered office: '+esc(r.ro)+
      (r.ro_ours?' <b>(ours)</b>':'')+'</div><input type="hidden" name="company_name" value="'+esc(r.name)+'">';
    var c = r.client;
    if(c) h += '<div class="ok">Client database: <b>'+esc(c.company_name)+'</b> '+esc(c.client_id)+' – status <b>'+esc(c.status)+
      '</b>, start '+esc(c.start_date||'?')+', expiry '+esc(c.expiry||'?')+(c.package?', '+esc(c.package):'')+(c.reseller?', reseller '+esc(c.reseller):'')+'</div>';
    (r.warnings||[]).forEach(function(w){ h += '<div class="warn">⚠ '+esc(w)+'</div>' });
    (r.previous||[]).forEach(function(p){ h += '<div class="warn">An RP07 pack already exists for this company ('+esc(p.when.slice(0,10))+', '+esc(p.status)+') – <a href="/forms/rp07/job/'+p.job+'">open it</a></div>' });
    box.innerHTML = h;
    CLIENT = c; document.getElementById('client_json').value = JSON.stringify(c);
    var exp = c && c.expiry || '', today = '{{today}}';
    document.getElementById('client_active').value = (c && String(c.status).toLowerCase()=='active' && (!exp || exp > today)) ? '1' : '';
    setv('d_start', c && c.start_date); setv('d_exp', exp); setv('d_wd', exp && exp <= today ? exp : ''); setv('acct', c && c.client_id);
    document.getElementById('use_ro').checked = r.ro_ours && !r.ro_default;
    ['building','street','town','county','postcode'].forEach(function(k){ setv('b_'+k, r.ro_fields[k]) });
    var t = document.getElementById('ppl'); while(t.rows.length > 1) t.deleteRow(1); pn = 0;
    r.people.forEach(addP);
    document.getElementById('rest').classList.remove('hide');
    rebuild();
  }).catch(function(e){ box.innerHTML = '<div class="bad">Look-up failed: '+esc(e)+'</div>' });
}
function rebuild(){
  fetch('/forms/rp07/reason', {method:'POST', body:new FormData(document.getElementById('ff'))})
    .then(function(r){return r.json()}).then(function(r){ document.getElementById('reason').value = r.reason });
}
document.getElementById('num').addEventListener('keydown', function(e){ if(e.key=='Enter'){ e.preventDefault(); lookup() } });
function beforeSubmit(){
  var p = [];
  if(!document.querySelector('[name=company_name]')) p.push('Press Look up first.');
  if(!document.getElementById('d_start').value || !document.getElementById('d_exp').value || !document.getElementById('d_wd').value) p.push('Fill in the service start, expiry and withdrawn dates.');
  if(document.getElementById('client_active').value && !document.querySelector('[name=override]').checked) p.push('This client is ACTIVE in the database – tick the override box only if they have really left.');
  if(p.length){ alert(p.join('\n')); return false }
  return confirm('Create the RP07 pack for this company?');
}
</script>
{% endblock %}"""

BULK_PAGE = r"""{% extends "base" %}{% block body %}
<div class="card"><h1>RP07 packs – bulk result</h1>
<table><tr><th>Company number</th><th>Company</th><th>Result</th><th></th></tr>
{% for x in results %}<tr><td>{{x.number}}</td><td>{{x.company}}</td><td>{{x.result}}</td>
<td>{% if x.job %}<a class="btn small secondary" href="/forms/rp07/job/{{x.job}}">Open</a>{% endif %}</td></tr>{% endfor %}</table>
<div class="btnrow" style="margin-top:12px"><a class="btn" href="/forms/rp07">Back to RP07</a></div>
<p class="muted">Check each pack before posting. Skipped companies can be done one at a time on the RP07 page.</p></div>
{% endblock %}"""

SETTINGS_PAGE = r"""{% extends "base" %}{% block body %}
<style>.fgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:4px 18px}</style>
<div class="card"><h1>RP07 settings</h1><p class="muted"><a href="/forms/rp07">← RP07 packs</a></p>
<form method="post" action="/forms/rp07/settings" enctype="multipart/form-data">
<h2>Applicant (RP07 part A – us)</h2>
<div class="fgrid">
<div><label>Corporate / firm name</label><input type="text" name="corp_name" value="{{s.corp_name}}"></div>
<div><label>Building name/number</label><input type="text" name="building" value="{{s.building}}"></div>
<div><label>Street</label><input type="text" name="street" value="{{s.street}}"></div>
<div><label>Post town</label><input type="text" name="town" value="{{s.town}}"></div>
<div><label>County</label><input type="text" name="county" value="{{s.county}}"></div>
<div><label>Postcode</label><input type="text" name="postcode" value="{{s.postcode}}"></div>
<div><label>Country</label><input type="text" name="country" value="{{s.country}}"></div>
<div><label>Email</label><input type="text" name="email" value="{{s.email}}"></div>
<div><label>Telephone (presenter box)</label><input type="text" name="phone" value="{{s.phone}}"></div>
<div><label>Authenticating name (part C2)</label><input type="text" name="auth_name" value="{{s.auth_name}}"></div>
<div><label>Contact name (presenter / letter)</label><input type="text" name="contact_name" value="{{s.contact_name}}"></div>
<div><label>Leaseholder (letter wording)</label><input type="text" name="leaseholder" value="{{s.leaseholder}}"></div>
<div><label>Letterhead name (top right of certificate / cover letter)</label><input type="text" name="letterhead" value="{{s.letterhead}}"></div>
<div><label>Our address (letter wording)</label><input type="text" name="our_address" value="{{s.our_address}}"></div>
</div>
<h2 style="margin-top:22px">Standing evidence (added to packs)</h2>
<p class="muted">Upload once: our lease / rental agreement, a recent utility bill, … "Add by default" files are ticked on every new pack.</p>
{% if s.evidence %}<table><tr><th>Label (shown in the pack)</th><th>File</th><th>Add by default</th><th>Added</th><th></th></tr>
{% for e in s.evidence %}<tr><td><input type="text" name="lab_{{e.id}}" value="{{e.label}}"></td>
<td><a href="/forms/rp07/settings/file/{{e.id}}" target="_blank">{{e.file}}</a></td>
<td><input type="checkbox" name="def_{{e.id}}" value="1" {% if e.default %}checked{% endif %} style="width:16px;height:16px"></td>
<td>{{e.added|ukdate}}</td>
<td><button class="btn small secondary" form="rm_{{e.id}}" onclick="return confirm('Remove {{e.label}}?')">Remove</button></td></tr>{% endfor %}</table>{% endif %}
<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;margin-top:10px">
<div style="flex:1 1 220px"><label>New evidence file (PDF, photo or Word)</label><input type="file" name="file" accept="application/pdf,image/*,.docx"></div>
<div style="flex:1 1 220px"><label>Label</label><input type="text" name="new_label" placeholder="e.g. Lease – 4-6 Greatorex Street"></div></div>
<div style="margin-top:16px"><button class="btn" type="submit">Save settings</button></div>
</form>
{% for e in s.evidence %}<form id="rm_{{e.id}}" method="post" action="/forms/rp07/settings/remove/{{e.id}}"></form>{% endfor %}
</div>
{% endblock %}"""

JOB_PAGE = r"""{% extends "base" %}{% block body %}
<style>
.doclist{display:grid;grid-template-columns:320px 1fr;gap:18px}
@media(max-width:900px){.doclist{grid-template-columns:1fr}}
.ditem{border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:8px;cursor:pointer;background:#fff}
.ditem:hover{border-color:#999}.ditem.on{border-color:#111;box-shadow:0 0 0 1px #111}
.ditem b{display:block;font-size:14px}.ditem .muted{font-size:12px;word-break:break-all}
#pv{border:1px solid var(--line);border-radius:8px;min-height:780px;background:#f3f3f3;overflow:auto}
#pv iframe{width:100%;height:800px;border:0;display:block}
select,textarea{padding:7px;border:1px solid #cbd5e1;border-radius:6px;font-family:inherit;font-size:14px}
</style>
<div class="card"><h1>RP07 – {{m.company}} <span class="muted" style="font-size:15px">{{m.number}}</span></h1>
<div class="dgrid">
 <div><b>Created</b>{{m.when|ukdate}} by {{m.staff}}</div>
 <div><b>Status</b><span class="pill {{'active' if r.status=='Address defaulted' else 'hold'}}">{{r.status}}</span></div>
 <div><b>Service period</b>{{r.start|ukdate}} – {{r.expiry|ukdate}}</div>
 <div><b>Permission withdrawn</b>{{r.withdrawn|ukdate}}{% if r.notice %} · client told {{r.notice|ukdate}}{% endif %}</div>
 <div><b>Addresses to change</b>{% if r.use_ro %}Registered office{% if r.people %}; {% endif %}{% endif %}{% for p in r.people %}{{p.role}} {{p.name}}{% if not loop.last %}; {% endif %}{% endfor %}</div>
 <div><b>Post to</b>{{ ch_post|join(', ') }}</div>
 {% if r.client %}<div><b>Client record</b>{{r.client.client_id}} {{r.client.status}}{% if r.client.email %} · {{r.client.email}}{% endif %}</div>{% endif %}
 {% if r.override %}<div><b>Override</b>staff confirmed the client left</div>{% endif %}
</div>
<div class="btnrow" style="margin-top:14px"><a class="btn" href="/forms/job/{{m.job}}/file/{{m.files[0].file}}">⬇ Complete pack (PDF)</a>
<a class="btn secondary" href="/forms/job/{{m.job}}/zip">⬇ All files ZIP</a><a class="btn secondary" href="/forms/rp07">New RP07</a></div>
<p class="muted">Check every page. Post the complete pack to Companies House by a tracked service (they give no receipt), or upload it
online (Companies House "Upload a document" service, form RP07) and set the status to "Uploaded online".</p></div>

<div class="card"><h2 style="margin-top:0">Outcome</h2>
<form method="post" action="/forms/rp07/job/{{m.job}}/status" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
<div><label>Status</label><select name="status">{% for s in statuses %}<option {% if s==r.status %}selected{% endif %}>{{s}}</option>{% endfor %}</select></div>
<div style="flex:1 1 260px"><label>Note <span class="muted">(e.g. what Companies House asked for)</span></label><input type="text" name="note"></div>
<button class="btn" type="submit">Save status</button></form>
<form method="post" action="/forms/rp07/job/{{m.job}}/check" style="margin-top:10px"><button class="btn small secondary">Check the register now</button>
<span class="muted">reads the registered office from Companies House; marks "Address defaulted" automatically</span></form>
{% if r.history or r.checks %}<table style="margin-top:10px;font-size:13px"><tr><th>When</th><th>What</th><th>By</th></tr>
{% for h in (r.history + r.checks)|sort(attribute='when', reverse=True) %}<tr><td>{{h.when|ukdate}}</td><td>{{h.status or h.result}}{% if h.note %} – {{h.note}}{% endif %}</td><td>{{h.staff or 'register check'}}</td></tr>{% endfor %}</table>{% endif %}
</div>

<div class="card" id="post"><h2 style="margin-top:0">📦 Postage &amp; tracking</h2>
<p class="muted" style="margin-top:0">Upload the Post Office receipt / courier label (photo or PDF) – carrier, tracking number and date posted are read automatically. Then set the status to Posted.</p>
{% if m.shipments %}<table style="width:100%;border-collapse:collapse;font-size:14px">
<tr style="text-align:left"><th>Sent to</th><th>Carrier</th><th>Tracking number</th><th>Date posted</th><th>Slip</th><th></th></tr>
{% for x in m.shipments %}{% set i = loop.index0 %}<tr style="border-top:1px solid var(--line)">
<td><form id="sh{{i}}" method="post" action="/forms/job/{{m.job}}/shipment/{{i}}"></form><select form="sh{{i}}" name="sent_to">{% for o in ship_to %}<option {% if x.sent_to == o %}selected{% endif %}>{{o}}</option>{% endfor %}</select></td>
<td><input form="sh{{i}}" type="text" name="carrier" value="{{x.carrier}}" style="width:120px"></td>
<td><input form="sh{{i}}" type="text" name="tracking_no" value="{{x.tracking_no}}" style="width:190px;font-family:ui-monospace,Menlo,Consolas,monospace">
{% set u = track_url(x.carrier, x.tracking_no) %}{% if u %}<a href="{{u}}" target="_blank">track ↗</a>{% endif %}</td>
<td><input form="sh{{i}}" type="date" name="date_posted" value="{{x.date_posted}}"></td>
<td>{% if x.file %}<a href="/forms/job/{{m.job}}/slip/{{x.file}}" target="_blank">🧾 view</a>{% else %}<span class="muted">typed</span>{% endif %}</td>
<td style="white-space:nowrap"><input form="sh{{i}}" type="hidden" name="notes" value="{{x.notes}}"><button form="sh{{i}}" class="btn small" type="submit">Save</button>
<button form="sh{{i}}" class="btn small secondary" type="submit" name="action" value="remove" onclick="return confirm('Remove this tracking entry?')">Remove</button></td></tr>{% endfor %}</table>{% endif %}
<form method="post" action="/forms/job/{{m.job}}/slip" enctype="multipart/form-data" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;margin-top:12px">
<div><label>Sent to</label><select name="sent_to">{% for o in ship_to %}<option {% if o == 'Companies House' %}selected{% endif %}>{{o}}</option>{% endfor %}</select></div>
<div style="flex:1 1 240px"><label>Tracking slip (photo or PDF)</label><input type="file" name="file" accept="image/*,application/pdf"></div>
<div><label>or type the tracking number</label><input type="text" name="tracking_no" placeholder="optional"></div>
<button class="btn" type="submit">Add tracking</button></form>
</div>

<div class="card"><h2 style="margin-top:0">Reason given (part C1)</h2><p style="white-space:pre-wrap">{{r.reason}}</p></div>

<div class="doclist">
<div>{% for x in m.files %}<div class="ditem{% if loop.first %} on{% endif %}" data-f="{{x.file}}" data-k="{{x.kind}}" onclick="show(this)">
<b>{{x.label}}</b><span class="muted">{{x.file}}</span>
<div style="margin-top:6px"><a class="btn small secondary" href="/forms/job/{{m.job}}/file/{{x.file}}" onclick="event.stopPropagation()">⬇ Download</a></div></div>{% endfor %}</div>
<div id="pv"></div>
</div>
<script>
var base = '/forms/job/{{m.job}}/file/';
function show(el){
  document.querySelectorAll('.ditem').forEach(function(d){d.classList.remove('on')}); el.classList.add('on');
  var f = el.getAttribute('data-f'), pv = document.getElementById('pv');
  if(el.getAttribute('data-k')=='pdf'){ pv.innerHTML = '<iframe src="'+base+encodeURIComponent(f)+'?inline=1"></iframe>'; return }
  pv.innerHTML = '<p style="padding:16px">Word file – use Download to open it.</p>';
}
var first = document.querySelector('.ditem'); if(first) show(first);
</script>
{% endblock %}"""
