import argparse, json, os, random, re, sys, time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from dateutil import parser as dtparser
from dotenv import load_dotenv

# --------------------------- CONSTANTS ---------------------------------------

OUT_DIR = "out"
RUN_LOG = os.path.join(OUT_DIR, "run.log")
OUT_INVOICE = os.path.join(OUT_DIR, "invoice_a.json")
OUT_RX = os.path.join(OUT_DIR, "rx_it.json")

EC = {
    "RUN_START":"RUN_START","ENV_LOAD":"ENV_LOAD","CREDS_OK":"CREDS_OK","CREDS_MISSING":"CREDS_MISSING",
    "READ_FILE":"READ_FILE","AWS_CALL":"AWS_CALL","AWS_RETRY":"AWS_RETRY","AWS_FAIL":"AWS_FAIL","AWS_DOWNGRADE":"AWS_DOWNGRADE",
    "PARSE_START":"PARSE_START","PARSE_WARN":"PARSE_WARN","PARSE_DONE":"PARSE_DONE","OUTPUT_SAVED":"OUTPUT_SAVED","RUN_DONE":"RUN_DONE",
}

RE_DATE_IT = r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\b"
RE_AMOUNT   = r"(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2}))"

# --------------------------- HELPERS -----------------------------------------

def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def ensure_out():
    os.makedirs(OUT_DIR, exist_ok=True)

def jwrite(path: str, obj: Any):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)

def clean(s: Optional[str]) -> str:
    return re.sub(r"\s+", " ", s or "").strip()

def decomma(s: str) -> str:
    return s.replace(".", "").replace(",", ".").strip()

def to_float(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    try:
        return float(decomma(s))
    except Exception:
        return None

def norm_conf(avg: float) -> float:
    """Bring Textract confidence to [0,1] regardless of source scale."""
    return avg/100.0 if avg > 1 else avg

def _first(text: str, pattern: str) -> Optional[str]:
    m = re.search(pattern, text, re.I)
    if not m: return None
    for g in m.groups() or []:
        if g: return g
    return m.group(0)

def _first_match(pattern: str, text: str) -> Optional[str]:
    m = re.search(pattern, text, re.I)
    return m.group(0) if m else None

def _norm_date(s: Optional[str]) -> Optional[str]:
    if not s: return None
    try:
        dt = dtparser.parse(s, dayfirst=True, fuzzy=True)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return None

def read_file_bytes(path: str, log: "JsonLogger") -> bytes:
    ensure_out()
    log.info(EC["READ_FILE"], f"reading {path}")
    with open(path, "rb") as f:
        return f.read()

# --------------------------- LOGGER ------------------------------------------

class JsonLogger:
    def __init__(self, run_id: str):
        self.run_id = run_id
        ensure_out()

    def log(self, code: str, msg: str, extra: Optional[Dict[str, Any]] = None):
        rec = {"ts": now_utc_iso(), "run_id": self.run_id, "event_code": code, "msg": msg}
        if extra: rec["extra"] = extra
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"[{code}] {msg}")

    def info(self, code: str, msg: str, **extra):
        self.log(code, msg, extra or None)

# --------------------------- AWS WRAPPER (BACKOFF) ---------------------------

class TextractClient:
    """Boto3 wrapper with capped exponential backoff + full jitter + logging."""
    def __init__(self, logger: JsonLogger, region: Optional[str]=None, max_attempts:int=6):
        self.log = logger
        self.client = boto3.client("textract", region_name=region)
        self.max_attempts = max_attempts

    def _sleep(self, attempt:int)->float:
        base = 0.5; cap = 8.0
        sl = min(cap, base*(2**(attempt-1)))
        delay = random.uniform(0, sl)
        time.sleep(delay)
        return delay

    def call(self, fn_name:str, **kwargs):
        for attempt in range(1, self.max_attempts+1):
            try:
                self.log.info(EC["AWS_CALL"], f"{fn_name} attempt {attempt}")
                return getattr(self.client, fn_name)(**kwargs)
            except (EndpointConnectionError, ReadTimeoutError) as e:
                self.log.info(EC["AWS_RETRY"], "network/timeout", attempt=attempt, sleep=self._sleep(attempt), error=str(e))
            except ClientError as e:
                code = e.response["Error"].get("Code","")
                status = int(e.response.get("ResponseMetadata",{}).get("HTTPStatusCode",0))
                if code in {"ThrottlingException","ProvisionedThroughputExceededException"} or status in {429,500,502,503,504}:
                    self.log.info(EC["AWS_RETRY"], "throttling/server", attempt=attempt, sleep=self._sleep(attempt), aws_code=code, status=status)
                else:
                    self.log.info(EC["AWS_FAIL"], "client_error", aws_code=code, status=status, error=str(e))
                    raise
        raise RuntimeError(f"Textract call {fn_name} failed after {self.max_attempts} attempts")

# --------------------------- TABLES UTILS ------------------------------------

class TextractTables:
    """Build list of tables (matrix of strings) from AnalyzeDocument Blocks."""
    @staticmethod
    def build_tables(blocks: List[Dict[str,Any]])->List[List[List[str]]]:
        by_id = {b["Id"]: b for b in blocks}
        out = []
        for b in blocks:
            if b.get("BlockType") != "TABLE":
                continue
            cells = []
            for rel in b.get("Relationships", []) or []:
                if rel.get("Type") != "CHILD": continue
                for cid in rel.get("Ids", []) or []:
                    cell = by_id.get(cid)
                    if not cell or cell.get("BlockType") != "CELL": continue
                    parts = []
                    for r in cell.get("Relationships", []) or []:
                        if r.get("Type") != "CHILD": continue
                        for wid in r.get("Ids", []) or []:
                            wb = by_id.get(wid, {})
                            if wb.get("BlockType") == "WORD":
                                parts.append(wb.get("Text", ""))
                            elif wb.get("BlockType") == "SELECTION_ELEMENT" and wb.get("SelectionStatus") == "SELECTED":
                                parts.append("☑")
                    txt = clean(" ".join(parts))
                    cells.append({"row":cell.get("RowIndex"),"col":cell.get("ColumnIndex"),"text":txt})
            max_row = max((c["row"] for c in cells), default=0)
            max_col = max((c["col"] for c in cells), default=0)
            table = [["" for _ in range(max_col)] for _ in range(max_row)]
            for c in cells:
                table[c["row"]-1][c["col"]-1] = c["text"]
            out.append(table)
        return out

def _slug(s:str)->str:
    s = clean(s).lower()
    s = (s.replace("à","a").replace("è","e").replace("é","e")
           .replace("ì","i").replace("ò","o").replace("ù","u").replace("’","'"))
    return re.sub(r"[^a-z0-9]+","_", s).strip("_")

def _best_col(header_slugs: List[str], candidates: List[str]) -> Optional[int]:
    for i,h in enumerate(header_slugs):
        for c in candidates:
            if c in h: return i
    return None

def _pick_header_row(table: List[List[str]], max_rows:int=5)->Optional[int]:
    want = [
        ["codice","code"],
        ["descrizione","description","prestazione","esame"],
        ["quantita","qta","quantita_"],
        ["prezzo_ticket","prezzo","ticket","importo","totale"],
        ["prezzo_privato_iva","prezzo_privato","privato","iva"]
    ]
    best_idx, best_score = None, -1
    for r in range(min(max_rows, len(table))):
        row = table[r]
        sl = [_slug(x) for x in row]
        score = sum(1 for group in want if _best_col(sl, group) is not None)
        if score > best_score:
            best_score, best_idx = score, r
    return best_idx

# --------------------------- MODELS ------------------------------------------

@dataclass
class LineItem:
    description: str
    qty: Optional[float]
    unit_price: Optional[float]
    total: Optional[float]

@dataclass
class InvoiceResult:
    source_files: List[str]
    invoice_number: Optional[str]
    issue_date: Optional[str]
    due_date: Optional[str]
    supplier_name: Optional[str]
    line_items: List[LineItem]
    currency: Optional[str]
    invoice_total: Optional[float]
    warnings: List[str]
    quality_score: float
    quality_formula: str
    fetched_at: str

@dataclass
class RxMedication:
    drug_name: str
    dosage_text: Optional[str]
    frequency_text: Optional[str]
    duration_days: Optional[int]
    quantity: Optional[int]

@dataclass
class RxResult:
    source_file: str
    language: str
    prescription_date: Optional[str]
    prescriber_name: Optional[str]
    prescriber_id: Optional[str]
    medications: List[RxMedication]
    notes: Optional[str]
    warnings: List[str]
    quality_score: float
    quality_formula: str
    fetched_at: str

# --------------------------- INVOICE PARSERS ---------------------------------

class InvoiceParser:
    """AnalyzeExpense → normalized invoice fields."""
    def __init__(self, log: "JsonLogger"): self.log=log

    def parse(self, resp: Dict[str,Any], source_files: List[str], conf_avg_raw: float) -> InvoiceResult:
        docs = resp.get("ExpenseDocuments", []) or []

        def pick_summary(keys: List[str]) -> Optional[str]:
            for d in docs:
                for sf in d.get("SummaryFields", []) or []:
                    t = (sf.get("Type") or {}).get("Text","")
                    ld = (sf.get("LabelDetection") or {}).get("Text","")
                    vd = (sf.get("ValueDetection") or {}).get("Text","")
                    if any(k.lower() in (t or "").lower() for k in keys) and vd: return vd
                    if any(k.lower() in (ld or "").lower() for k in keys) and vd: return vd
            return None

        invoice_number = pick_summary(["invoice","fattura","numero","no.","n°"])
        issue_date     = pick_summary(["date","data","issue date","data documento"])
        due_date       = pick_summary(["due date","scadenza"])
        supplier_name  = pick_summary(["vendor","supplier","fornitore","ragione sociale"])
        currency       = pick_summary(["currency","valuta","eur","€"]) or "EUR"
        tot_txt        = pick_summary(["total","totale documento","totale"])
        invoice_total  = to_float(tot_txt) if tot_txt else None

        items: List[LineItem] = []
        for d in docs:
            for grp in d.get("LineItemGroups", []) or []:
                for li in grp.get("LineItems", []) or []:
                    desc=qty=unit=tot=None
                    for f in li.get("LineItemExpenseFields", []) or []:
                        t=(f.get("Type") or {}).get("Text","").lower()
                        v=(f.get("ValueDetection") or {}).get("Text","")
                        if not v: continue
                        if "item" in t or "description" in t or "desc" in t: desc=clean(v)
                        elif "quantity" in t or "qty" in t: qty=to_float(v)
                        elif "unit price" in t or "price" in t or "unit_cost" in t: unit=to_float(v)
                        elif "amount" in t or "total" in t or "line_total" in t: tot=to_float(v)
                    if desc or qty or unit or tot:
                        items.append(LineItem(desc or "", qty, unit, tot))

        recon = 0.0
        if items and invoice_total is not None:
            s = sum(li.total or 0 for li in items)
            if abs(s-invoice_total) <= max(0.5, 0.01*invoice_total): recon = 1.0

        completeness = sum(1 for v in {
            "invoice_number":invoice_number,"issue_or_due_date":(issue_date or due_date),
            "supplier_name":supplier_name,"invoice_total":invoice_total,"at_least_one_item":bool(items)
        }.values() if v)/5

        q = round(0.5*norm_conf(conf_avg_raw) + 0.3*completeness + 0.2*recon, 4)
        return InvoiceResult(source_files, invoice_number, _norm_date(issue_date), _norm_date(due_date),
                             supplier_name, items, "EUR", invoice_total, [],
                             q, "quality = 0.5*avg_conf + 0.3*completeness + 0.2*reconciliation", now_utc_iso())

class InvoiceFromTablesParser:
    def __init__(self, log: "JsonLogger"): self.log=log

    @staticmethod
    def _combined_header_slugs(table: List[List[str]], header_row_idx: int, extra_rows: int = 2) -> List[str]:
        rows = table[header_row_idx: min(len(table), header_row_idx + 1 + extra_rows)]
        max_cols = max((len(r) for r in rows), default=0)
        slugs: List[str] = []
        for c in range(max_cols):
            parts = []
            for r in rows:
                if c < len(r):
                    txt = clean(r[c])
                    if txt and len(txt) <= 25:
                        parts.append(txt)
            slugs.append(_slug(" ".join(parts)))
        return slugs

    @staticmethod
    def _row_last_decimal_amount(cells: List[str]) -> Optional[float]:
        for txt in reversed(cells):
            m = re.findall(RE_AMOUNT, txt)
            if m:
                val = to_float(m[-1])
                if val is not None:
                    return val
        return None

    def _find_total(self, lines_text: str) -> Optional[float]:
        m = re.search(r"(totale(?:\s+documento)?|importo(?:\s+totale)?|saldo\s+documento)[^\n€]*€?\s*" + RE_AMOUNT, lines_text, re.I)
        if m: return to_float(m.group(m.lastindex))
        cands = []
        for line in lines_text.splitlines():
            if "€" in line or re.search(r"\btotale\b", line, re.I):
                for a in re.findall(RE_AMOUNT, line):
                    v = to_float(a)
                    if v is not None: cands.append(v)
        return cands[-1] if cands else None

    def parse(self, analyze_doc_resp: Dict[str,Any], source_files: List[str], conf_avg_raw: float) -> InvoiceResult:
        blocks = analyze_doc_resp.get("Blocks", []) or []
        tables = TextractTables.build_tables(blocks)

        items: List[LineItem] = []
        for t in tables:
            if not t: continue
            hdr_idx = _pick_header_row(t)
            if hdr_idx is None: continue

            header_slugs = self._combined_header_slugs(t, hdr_idx, extra_rows=2)
            colmap = {
                "code": _best_col(header_slugs, ["codice","code"]),
                "desc": _best_col(header_slugs, ["descrizione","description","prestazione","esame"]),
                "qty":  _best_col(header_slugs, ["quantita","qta","quantita_"]),
                "p_ticket": _best_col(header_slugs, ["prezzo_ticket","ticket","prezzo"]),
                "p_priv":   _best_col(header_slugs, ["prezzo_privato_iva","prezzo_privato","privato","iva"]),
                "p_imp":    _best_col(header_slugs, ["importo","totale","amount"]),
            }

            start_row = hdr_idx + 1
            if start_row < len(t):
                maybe_hdr = " ".join(_slug(x) for x in t[start_row])
                if any(k in maybe_hdr for k in ["codice","descrizione","quantita","prezzo","importo","totale"]):
                    start_row += 1

            for row in t[start_row:]:
                cells = [c.strip() for c in row]
                code = row[colmap["code"]].strip() if colmap["code"] is not None and colmap["code"] < len(row) else ""
                desc = row[colmap["desc"]].strip() if colmap["desc"] is not None and colmap["desc"] < len(row) else ""
                full_desc = clean(" - ".join([p for p in [code, desc] if p]))
                if not full_desc: continue
                if re.search(r"(imponibile|totale|iva|bollo|sconto|acconto|franchigia)", full_desc, re.I):
                    continue

                qty = None
                if colmap["qty"] is not None and colmap["qty"] < len(row):
                    qty = to_float(row[colmap["qty"]])

                price_cells = []
                for k in ("p_ticket","p_priv","p_imp"):
                    idx = colmap[k]
                    if idx is not None and idx < len(row):
                        price_cells.append(row[idx])
                price = self._row_last_decimal_amount(price_cells or row[-4:])

                items.append(LineItem(full_desc, qty or 1.0, None, price))

        lines_text = "\n".join([clean(b.get("Text","")) for b in blocks if b.get("BlockType")=="LINE"])
        supplier = None
        for L in lines_text.splitlines()[:25]:
            if "marilab" in L.lower() or "s.r.l" in L.lower() or "s.p.a" in L.lower():
                supplier = clean(L); break

        inv_no = None
        m = re.search(r"\b(?:num(?:ero)?|n[°o])\s*(?:doc(?:umento)?|fattura)\b\s*[:\-]?\s*([A-Za-z0-9\-\/\.]*\d[A-Za-z0-9\-\/\.]*)", lines_text, re.I)
        if m: inv_no = m.group(1)

        issue_date = _norm_date(_first_match(RE_DATE_IT, lines_text))

        invoice_total = self._find_total(lines_text)
        if invoice_total is None and items:
            invoice_total = round(sum(li.total or 0 for li in items), 2)

        warnings = ["AnalyzeExpense denied; used AnalyzeDocument(TABLES) parser"]
        if not items: warnings.append("No priced line items found in tables")

        required = {"invoice_number": inv_no, "issue_or_due_date": issue_date, "supplier_name": supplier,
                    "invoice_total": invoice_total, "at_least_one_item": bool(items)}
        completeness = sum(1 for v in required.values() if v) / len(required)
        recon = 0.0
        if items and invoice_total:
            s = sum(li.total or 0 for li in items)
            if abs(s - invoice_total) <= max(0.5, 0.01 * invoice_total): recon = 1.0

        q = round(0.5*norm_conf(conf_avg_raw) + 0.3*completeness + 0.2*recon, 4)
        return InvoiceResult(source_files, inv_no, issue_date, None, supplier, items, "EUR",
                             invoice_total, warnings, q,
                             "quality = 0.5*avg_conf + 0.3*completeness + 0.2*reconciliation", now_utc_iso())

class InvoiceFromLinesParser:
    """Last-resort fallback: pick lines with decimal amounts (very permissive)."""
    def __init__(self, log:"JsonLogger"): self.log=log
    def parse(self, pages_lines: List[List[str]], source_files: List[str], conf_avg_raw: float) -> InvoiceResult:
        warnings = ["AnalyzeExpense/AnalyzeDocument denied; lines fallback"]
        all_lines = [ln for page in pages_lines for ln in page]
        text = "\n".join(all_lines)

        supplier = None
        for L in all_lines[:20]:
            if "marilab" in L.lower() or re.search(r"\bS\.r\.l\.|S\.p\.A\.\b", L): supplier=clean(L); break

        inv_no = None
        m = re.search(r"\b(?:num(?:ero)?|n[°o])\s*(?:doc(?:umento)?|fattura)\b\s*[:\-]?\s*([A-Za-z0-9\-\/\.]*\d[A-Za-z0-9\-\/\.]*)", text, re.I)
        if m: inv_no = m.group(1)
        issue_date=_first_match(RE_DATE_IT, text)

        invoice_total = None
        for line in text.splitlines():
            if "€" in line or re.search(r"\btotale\b", line, re.I):
                a = _first(line, RE_AMOUNT)
                if a: invoice_total = to_float(a)

        items = []
        forbid = re.compile(r"(TOTALE|IMPO[NM]IBILE|IVA|BOLLI|SCONTO|ACCONTO|FRANCHIGIA|SALDO)", re.I)
        for L in all_lines:
            if forbid.search(L): continue
            a = _first(L, RE_AMOUNT)
            if not a: continue
            val = to_float(a)
            desc = clean(L.split(a)[0])[:200]
            if not desc or val is None: continue
            items.append(LineItem(desc, 1.0, None, val))

        if not items and invoice_total is not None:
            items = [LineItem("TOTAL (fallback)", None, None, invoice_total)]

        required = {"invoice_number":inv_no,"issue_or_due_date":issue_date,"supplier_name":supplier,
                  "invoice_total":invoice_total,"at_least_one_item":bool(items)}
        completeness = sum(1 for v in required.values() if v)/len(required)
        recon = 1.0 if invoice_total and abs(sum(li.total or 0 for li in items)-invoice_total) <= max(0.5,0.01*(invoice_total or 0)) else 0.0
        q = round(0.5*norm_conf(conf_avg_raw) + 0.3*completeness + 0.2*recon,4)
        return InvoiceResult(source_files, inv_no, _norm_date(issue_date), None, supplier, items, "EUR",
                             invoice_total, warnings, q, "quality = 0.5*avg_conf + 0.3*completeness + 0.2*reconciliation", now_utc_iso())

# --------------------------- RX PARSERS --------------------------------------

class RxItParser:
    """LINES fallback for Rx (very permissive)."""
    def __init__(self, log:"JsonLogger"): self.log=log
    def parse(self, resp: Dict[str,Any], source_file: str, conf_avg_raw: float) -> "RxResult":
        lines = [clean(b.get("Text")) for b in resp.get("Blocks",[]) or [] if b.get("BlockType") == "LINE" and b.get("Text")]
        text = "\n".join(lines)
        prescription_date = _norm_date(_first_match(RE_DATE_IT, text))
        prescriber_name = None
        m_doc=re.search(r"COGNOME\s+E\s+NOME\s+DEL\s+MEDICO[:\s-]*([A-ZÀ-Ù' ]{5,})", text, re.I)
        if m_doc: prescriber_name = clean(m_doc.group(1))
        prescriber_id = None
        m_cf = re.search(r"CODICE\s+FISCALE\s+DEL\s+MEDICO[:\s-]*([A-Z0-9]{8,16})", text, re.I)
        if m_cf: prescriber_id = m_cf.group(1)
        meds = [RxMedication(clean(L),None,None,None,None) for L in lines if re.search(r"\b(qta|quantit[aà]|prescrizione|prestazione|esame)\b", L, re.I)]
        completeness = sum(1 for v in [prescription_date,prescriber_name,bool(meds)] if v)/3
        recon = 1.0 if meds else 0.0
        q = round(0.5*norm_conf(conf_avg_raw) + 0.3*completeness + 0.2*recon,4)
        return RxResult(source_file,"it",prescription_date,prescriber_name,prescriber_id,meds,None,
                        [] if meds else ["TABLES unavailable; used lines fallback"], q,
                        "quality = 0.5*avg_conf + 0.3*completeness + 0.2*reconciliation", now_utc_iso())

class RxItTableParser:
    """AnalyzeDocument(TABLES) for Ricetta: PRESCRIZIONE | QTA | NOTA → medications[]."""
    def __init__(self, log:"JsonLogger"): self.log=log
    def parse(self, analyze_doc_resp: Dict[str,Any], source_file: str, conf_avg_raw: float) -> "RxResult":
        blocks = analyze_doc_resp.get("Blocks",[]) or []
        tables = TextractTables.build_tables(blocks)
        best = None; best_map = None; best_score =- 1
        for t in tables:
            if not t: continue
            hdr_idx = _pick_header_row(t)
            if hdr_idx is None: continue
            header = [_slug(x) for x in t[hdr_idx]]
            colmap = {
                "prescrizione": _best_col(header, ["prescrizione","prestazione","esame","descrizione"]),
                "qta": _best_col(header, ["qta","quantita","quantita_"]),
                "nota": _best_col(header, ["nota","note"])
            }
            score = sum(1 for v in colmap.values() if v is not None)
            if score>best_score: best, best_map, best_score = t, colmap, score
        meds = []
        if best and best_map and best_map["prescrizione"] is not None:
            hdr_idx = _pick_header_row(best)
            for row in best[hdr_idx+1:]:
                def cell(i): return (row[i] if i is not None and i<len(row) else "").strip()
                name = clean(cell(best_map["prescrizione"]))
                if not name: continue
                q = cell(best_map["qta"]) if best_map["qta"] is not None else ""
                qty = int(re.sub(r"\D","",q) or "1")
                meds.append(RxMedication(name,None,None,None,qty))
        lines_text = "\n".join([clean(b.get("Text","")) for b in blocks if b.get("BlockType")=="LINE"])
        prescription_date = _norm_date(_first_match(RE_DATE_IT, lines_text))
        prescriber_name = None
        m_doc = re.search(r"COGNOME\s+E\s+NOME\s+DEL\s+MEDICO[:\s-]*([A-ZÀ-Ù' ]{5,})", lines_text, re.I)
        if m_doc: prescriber_name = clean(m_doc.group(1))
        prescriber_id = None
        m_cf=re.search(r"CODICE\s+FISCALE\s+DEL\s+MEDICO[:\s-]*([A-Z0-9]{8,16})", lines_text, re.I)
        if m_cf: prescriber_id = m_cf.group(1)
        completeness = sum(1 for v in [prescription_date,prescriber_name,bool(meds)] if v)/3
        recon = (sum(1 for m in meds if (m.quantity or 0) >= 1)/len(meds)) if meds else 0.0
        q = round(0.5*norm_conf(conf_avg_raw) + 0.3*completeness + 0.2*recon, 4)
        return RxResult(source_file,"it",prescription_date,prescriber_name,prescriber_id,meds,None,
                        [] if meds else ["No rows parsed from PRESCRIZIONE/QTA table"], q,
                        "quality = 0.5*avg_conf + 0.3*completeness + 0.2*reconciliation", now_utc_iso())

# --------------------------- ORCHESTRATOR ------------------------------------

class TextractOrchestrator:
    def __init__(self, logger:"JsonLogger", region: Optional[str]=None):
        self.log=logger
        self.wrap=TextractClient(logger, region=region)

    def run_invoice(self, files: List[str]) -> InvoiceResult:
        docs_all = []; analyze_doc_blocks = []; confs = []; used_expense = False; used_tables = False; pages_lines = []
        for p in files:
            bts = read_file_bytes(p, self.log)
            try:
                resp = self.wrap.call("analyze_expense", Document={"Bytes": bts})
                used_expense = True
                docs_all.extend(resp.get("ExpenseDocuments",[]) or [])
                for ed in resp.get("ExpenseDocuments",[]) or []:
                    for sf in ed.get("SummaryFields",[]) or []:
                        vd = (sf.get("ValueDetection") or {})
                        if "Confidence" in vd: confs.append(float(vd["Confidence"]))
            except ClientError as e:
                self.log.info(EC["AWS_DOWNGRADE"], "invoice: analyze_expense denied → analyze_document", error=str(e))
                try:
                    resp = self.wrap.call("analyze_document", Document={"Bytes": bts}, FeatureTypes=["FORMS","TABLES"])
                    used_tables = True
                    analyze_doc_blocks.extend(resp.get("Blocks",[]) or [])
                    confs.extend([float(b.get("Confidence",0.0)) for b in resp.get("Blocks",[]) or [] if b.get("BlockType") == "LINE" and "Confidence" in b])
                except ClientError as e2:
                    self.log.info(EC["AWS_DOWNGRADE"], "invoice: analyze_document denied → detect_document_text", error=str(e2))
                    resp = self.wrap.call("detect_document_text", Document={"Bytes": bts})
                    lines = [clean(b.get("Text")) for b in resp.get("Blocks",[]) or [] if b.get("BlockType") == "LINE" and b.get("Text")]
                    pages_lines.append([l for l in lines if l])
                    confs.extend([float(b.get("Confidence",0.0)) for b in resp.get("Blocks",[]) or [] if b.get("BlockType") == "LINE" and "Confidence" in b])

        conf_avg_raw = round(sum(confs)/len(confs),4) if confs else 60.0

        if used_expense and docs_all:
            self.log.info(EC["PARSE_START"], "invoice parse (AnalyzeExpense)", pages=len(files), avg_conf=conf_avg_raw)
            res = InvoiceParser(self.log).parse({"ExpenseDocuments":docs_all}, files, conf_avg_raw)
        elif used_tables and analyze_doc_blocks:
            self.log.info(EC["PARSE_START"], "invoice parse (Tables)", pages=len(files), avg_conf=conf_avg_raw)
            res = InvoiceFromTablesParser(self.log).parse({"Blocks":analyze_doc_blocks}, files, conf_avg_raw)
        else:
            self.log.info(EC["PARSE_START"], "invoice parse (Lines fallback)", pages=len(files), avg_conf=conf_avg_raw)
            res = InvoiceFromLinesParser(self.log).parse(pages_lines, files, conf_avg_raw)

        self.log.info(EC["PARSE_DONE"], "invoice parsed", items=len(res.line_items), quality=res.quality_score)
        return res

    def run_rx_it(self, path: str) -> "RxResult":
        bts = read_file_bytes(path, self.log)
        used_tables = False
        try:
            resp = self.wrap.call("analyze_document", Document={"Bytes": bts}, FeatureTypes=["FORMS","TABLES"]); used_tables=True
        except ClientError as e:
            self.log.info(EC["AWS_DOWNGRADE"], "rx_it: analyze_document denied → detect_document_text", error=str(e))
            resp = self.wrap.call("detect_document_text", Document={"Bytes": bts})
        confs = [float(b.get("Confidence",0.0)) for b in resp.get("Blocks",[]) or [] if b.get("BlockType")=="LINE"]
        conf_avg_raw = round(sum(confs)/len(confs),4) if confs else 60.0
        if used_tables:
            self.log.info(EC["PARSE_START"], "rx_it parse (TABLES)", avg_conf=conf_avg_raw)
            res = RxItTableParser(self.log).parse(resp, path, conf_avg_raw)
        else:
            self.log.info(EC["PARSE_START"], "rx_it parse (LINES)", avg_conf=conf_avg_raw)
            res = RxItParser(self.log).parse(resp, path, conf_avg_raw)
        self.log.info(EC["PARSE_DONE"], "rx_it parsed", meds=len(res.medications), quality=res.quality_score)
        return res

# --------------------------- CREDS & CLI -------------------------------------

def load_creds_and_region(log:"JsonLogger", cli_region: Optional[str]) -> str:
    load_dotenv()
    log.info(EC["ENV_LOAD"], ".env loaded (if present)")
    missing = [k for k in ("AWS_ACCESS_KEY_ID","AWS_SECRET_ACCESS_KEY") if not os.getenv(k)]
    if missing:
        log.info(EC["CREDS_MISSING"], "AWS env vars missing", missing=",".join(missing))
        sys.exit(2)
    region = cli_region or os.getenv("AWS_DEFAULT_REGION") or "eu-west-1"
    try:
        ident = boto3.client("sts", region_name=region).get_caller_identity()
        ak = os.getenv("AWS_ACCESS_KEY_ID","")
        log.info(EC["CREDS_OK"], "caller identity ok", account=ident.get("Account"), arn=ident.get("Arn"), key_last4=ak[-4:], region=region)
    except Exception as e:
        log.info(EC["CREDS_OK"], "skip STS check (error)", error=str(e), region=region)
    return region

def parse_args()->argparse.Namespace:
    p = argparse.ArgumentParser(description="AWS Textract Document Extraction (.env, resilient)")
    p.add_argument("--doc-type", required=True, choices=["invoice","rx_it"])
    p.add_argument("--file", required=True, help="Primary file (jpg/png/pdf)")
    p.add_argument("--extra", nargs="*", help="Extra pages (invoice)")
    p.add_argument("--region", default=None)
    return p.parse_args()

def main():
    args = parse_args()
    run_id = f"a2-{int(time.time())}"
    log = JsonLogger(run_id)
    log.info(EC["RUN_START"], "start", doc_type=args.doc_type)
    region = load_creds_and_region(log, args.region)
    orch = TextractOrchestrator(log, region=region)

    if args.doc_type == "invoice":
        pages = [args.file]+(args.extra or [])
        res = orch.run_invoice(pages)
        payload = {"profile":"invoice_v1","fetched_at":res.fetched_at,"source_files":res.source_files,
                 "invoice_number":res.invoice_number,"issue_date":res.issue_date,"due_date":res.due_date,
                 "supplier_name":res.supplier_name,"line_items":[asdict(li) for li in res.line_items],
                 "currency":res.currency,"invoice_total":res.invoice_total,"warnings":res.warnings,
                 "quality_score":res.quality_score,"quality_formula":res.quality_formula}
        jwrite(OUT_INVOICE, payload); log.info(EC["OUTPUT_SAVED"], f"invoice → {OUT_INVOICE}")
    else:
        res=orch.run_rx_it(args.file)
        payload = {"profile":"rx_it_v1","fetched_at":res.fetched_at,"source_file":res.source_file,"language":res.language,
                 "prescription_date":res.prescription_date,"prescriber_name":res.prescriber_name,"prescriber_id":res.prescriber_id,
                 "medications":[asdict(m) for m in res.medications],"notes":res.notes,"warnings":res.warnings,
                 "quality_score":res.quality_score,"quality_formula":res.quality_formula}
        jwrite(OUT_RX, payload); log.info(EC["OUTPUT_SAVED"], f"rx_it → {OUT_RX}")
    log.info(EC["RUN_DONE"], "done")

if __name__=="__main__":
    main()