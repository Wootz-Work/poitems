"""
PO Assemblies page API.

The page (frontend/po-assemblies.html) shows the line items the PO extractor wrote to the
Glide "Extracted PO Items" table for one PO, lets the user edit them and pick a parent
assembly (a group) and a project for each, and then creates:

- one Assemblies row per standalone item, and
- one Assemblies row per group, with each member added to Child Parts under it,
- a Drawings row for every assembly and child, with a placeholder PDF to be replaced later,

and marks the PO as accepted.

Every edit is saved straight back to the Extracted PO Items table, so that table is the
working copy and nothing is lost when the page is closed before submitting.
"""
import asyncio
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

GLIDE_API = "https://api.glideapp.io/api/function"
# Glide accepts at most 500 mutations per mutateTables call
MAX_MUTATIONS_PER_CALL = 500

LINE_ITEMS_TABLE = "native-table-d92757f1-325f-4ec8-87a0-98569c3e215a"
PO_TABLE = "native-table-992ebb81-8eed-4e60-b723-aa4e0efa6af5"
ASSEMBLIES_TABLE = "native-table-0GrR50EycwTGYCIFfPMT"
CHILD_PARTS_TABLE = "native-table-3HZdeQgfDL37ac2rc3kF"
DRAWINGS_TABLE = "native-table-unGdNRqsjTPlBDZB2629"
USERS_TABLE = "native-table-UDMQGdMm5t2u9QY1DxE5"
PROCESS_ASSEMBLY_TABLE = "native-table-31284987-7862-409d-90ff-b863a3218ad9"
ALL_PROJECTS_TABLE = "native-table-8ZLIhesfVzQwYVkjYYHy"

# Extracted PO Items table: code key -> Glide column id
LI = {
    "poRowId": "IhlTs",
    "partNumber": "Name",
    "partName": "NgFQP",
    "quantity": "xXZoM",
    "currentStatus": "W7Gm5",
    "category": "1frCA",
    "partOfGroup": "BMGEr",
    "groupName": "W9ymr",
    "groupMaster": "5e7R4",
    "groupMasterPartNumber": "aZmWe",
    "rejected": "9WSDf",
    "addedAsAssembly": "S6LdV",
    "project": "xHvaN",
    "drawing": "d1hZx",
    "drawings": "yfDL9",
    "accepted": "kz6m3",
    "deferred": "nVpVa",
    "mfgStartDate": "pTQeb",
    "dispatchDate": "ERhTI",
}

# Purchase Order table
PO_PROJECTS = "4L30B"  # "Added To Projects", comma separated
PO_NUMBER = "VGJKq"
PO_CUSTOMER = "6VtPa"
PO_ACCEPTED = "K1Nbh"
PO_APPROVED_BY = "zuGSm"
PO_APPROVED_AT = "Kygc4"
PO_ATTACHMENT_IDS = "XOAZw"  # Google Drive file ids, comma separated
PO_BODY = "Name"  # the PO email's body
# {"<project>": {"admin": "<name>", "email": "<email>"}}, as JSON
PO_PROJECT_LEADS = "TFg6C"
PO_SHIPMENT_MODE = "kRvWx"

# Drawings table
DWG = {
    "partNumber": "nlHAO",
    "project": "VQlMl",
    "partName": "Name",
    "drawing": "9iB5E",
    "quantity": "zbUI2",
    "currentStatus": "Sjgh3",
    "assemblyRowId": "fdWAC",
    "type": "kECjB",  # "Type - user": Assembly or Part
    # Secure drawings store (live Wootz.Browser ids), instead of a link in "drawing":
    "fileId": "DLw5c",  # DV shared fileId: the current file (what the viewer opens)
    "fileName": "V6pwl",  # DV file name: the current file's name
    "drawingFileId": "wW5J3",  # DV Drawing fileId: the row's original file (what "drawing" would have held)
}
DRAWING_TYPE_ASSEMBLY = "Assembly"
DRAWING_TYPE_PART = "Part"

# Process assembly table
PROC = {
    "name": "Name",
    "phase": "gfuzZ",
    "assembly": "XPmf3",
    "project": "baR8D",
    "addedBy": "lwC9L",
    "addedAt": "FkA5h",
}
# The processes every new assembly starts with: (process, phase)
DEFAULT_PROCESSES = (
    ("RM Procurement", "0"),
    ("Final QC", "Pre Final"),
    ("Packaging", "Final"),
)

# All projects table: the project name is "<Company> <Sequence>", e.g. "Unnati" + 185 -> "Unnati 185"
PROJECT_COMPANY = "Name"
PROJECT_SEQUENCE = "Wwcz7"
PROJECT_BROWSER_VISIBILITY = "LVpai"

# Users table
USER_EMAIL = "Email"
USER_ROLE = "Role"
USER_NAME = "Name"

# Assemblies table
ASM = {
    "project": "5DWpY",
    "partNumber": "Name",
    "partName": "Mzfxa",
    "quantity": "Jby1Y",
    "category": "jdTVs",
    "drawing": "yfaWu",
    "currentStatus": "Jgyps",
    "drawings": "4oKzo",
    "packageAssembly": "S8XG9",
    "extractedRowId": "u53LD",
    "mfgStartDate": "6JmvW",
    "dispatchDate": "QNggY",
    "internalPoc": "HqYCY",
    "projectLead": "EFeaI",
    "shipmentMode": "7T9Ob",
    "company": "Z3Kqh",
}

# Child Parts table
CP = {
    "partNumber": "remote\u001dPart number",
    "parentDrawingNumber": "remote\u001dParent drawing number",
    "drawingNumber": "remote\u001dDrawing number",
    "quantity": "remote\u001dQuantity",
    "project": "remote\u001dProject Name",
    "description": "qkM5k",
    "itemNumber": "remote\u001dItem #",
}

# Same constant the extractor writes for every row
CURRENT_STATUS = "Mfg"
# Status set on an existing assembly (and its drawing) that is removed from a project
CANCELLED_STATUS = "Cancelled"

# Statuses the page offers for an item
STATUSES = ("Mfg", "Sampling")

STRING_FIELDS = {"partNumber", "partName", "groupName", "project"}
BOOL_FIELDS = {"partOfGroup", "rejected", "groupMaster"}
DATE_FIELDS = {"mfgStartDate", "dispatchDate"}
# Fields the page may write. `rejected` is how the page removes a row.
EDITABLE_FIELDS = STRING_FIELDS | BOOL_FIELDS | DATE_FIELDS | {"quantity", "currentStatus"}


class GlideClient:
    def __init__(self, api_key, app_id):
        self.api_key = api_key
        self.app_id = app_id
        self._client = None

    def _http(self):
        # One long-lived client keeps the TLS connection to Glide warm between requests
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=30.0,
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            )
        return self._client

    async def query(self, table):
        """All rows of a table, following Glide's pagination."""
        rows, start_at = [], None
        while True:
            query = {"tableName": table, "utc": True}
            if start_at:
                query["startAt"] = start_at
            res = await self._http().post(
                f"{GLIDE_API}/queryTables", json={"appID": self.app_id, "queries": [query]}
            )
            res.raise_for_status()
            result = res.json()[0]
            rows.extend(result.get("rows", []))
            start_at = result.get("next")
            if not start_at:
                return rows

    async def mutate(self, mutations):
        """Runs the mutations in order, at most MAX_MUTATIONS_PER_CALL per call. Returns one result per mutation."""
        results = []
        for start in range(0, len(mutations), MAX_MUTATIONS_PER_CALL):
            batch = mutations[start:start + MAX_MUTATIONS_PER_CALL]
            res = await self._http().post(
                f"{GLIDE_API}/mutateTables", json={"appID": self.app_id, "mutations": batch}
            )
            res.raise_for_status()
            results.extend(res.json())
        return results


_glide = None


def get_glide():
    global _glide
    if _glide is None:
        _glide = GlideClient(os.getenv("GLIDE_API_KEY"), os.getenv("GLIDE_APP_ID"))
    return _glide


# --- Placeholder drawings ---------------------------------------------------------

PLACEHOLDER_NOTE = "Replace original drawing here"


def _latin1(text):
    # The PDF core fonts only cover Latin-1; anything else becomes "?"
    return text.encode("latin-1", "replace").decode("latin-1")


def placeholder_pdf(part_number, part_name):
    """Portrait A4 page with the part name, part number and a note, centred."""
    from fpdf import FPDF

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.set_margins(20, 20, 20)
    pdf.set_y(115)
    pdf.set_font("Helvetica", size=26)
    pdf.multi_cell(0, 12, _latin1(part_name or part_number), align="C")
    pdf.ln(6)
    pdf.set_font("Helvetica", size=16)
    pdf.multi_cell(0, 9, _latin1(f"Part number: {part_number}"), align="C")
    pdf.ln(10)
    # The call to action: orange and bold so it stands out on the page
    pdf.set_font("Helvetica", style="B", size=16)
    pdf.set_text_color(204, 85, 0)  # burnt orange #CC5500
    pdf.multi_cell(0, 8, PLACEHOLDER_NOTE, align="C")
    return bytes(pdf.output())


def safe_file_name(name):
    """Keeps the part number as the file name, minus characters that break a URL path."""
    return re.sub(r'[\\/?#%&<>:"|*]+', "-", name).strip() or "drawing"


class CloudinaryUploader:
    def __init__(self):
        import cloudinary

        cloudinary.config(
            cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
            api_key=os.getenv("CLOUDINARY_API_KEY"),
            api_secret=os.getenv("CLOUDINARY_API_SECRET"),
        )

    async def upload_pdf(self, project, part_number, data, user=None):
        import cloudinary.uploader

        result = await asyncio.to_thread(
            cloudinary.uploader.upload,
            io.BytesIO(data),
            resource_type="raw",  # required for PDFs
            # One folder per project; the file itself is named after the part number
            public_id=f"po-drawings/{safe_file_name(project)}/{safe_file_name(part_number)}.pdf",
            overwrite=True,
        )
        # The column values the drawing row gets
        return {DWG["drawing"]: result["secure_url"]}


class SecureFilesUploader:
    """Keeps the placeholder in the Wootz secure drawings store; the row gets its file id and name, no link."""

    def __init__(self):
        from dv_files import DvFilesUploader

        self.files = DvFilesUploader()

    async def upload_pdf(self, project, part_number, data, user=None):
        stored = await self.files.upload(f"{safe_file_name(part_number)}.pdf", data, user=user)
        # A new row: its original file is also its current one.
        return {DWG["drawingFileId"]: stored["fileId"], DWG["fileId"]: stored["fileId"], DWG["fileName"]: stored["fileName"]}


_uploader = None


def get_uploader():
    """The secure store when DV_FILES_URL and DV_FILES_SECRET are set, else Cloudinary (as before)."""
    global _uploader
    if _uploader is None:
        from dv_files import dv_configured

        _uploader = SecureFilesUploader() if dv_configured() else CloudinaryUploader()
    return _uploader


# --- Email ---------------------------------------------------------------------------

def _env_flag(name, default=False):
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "on")


def _env_first(*names):
    """The first of these environment variables that is set and not blank."""
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


class Mailer:
    """
    Sends the "now in manufacturing" email through Microsoft Graph, as the mailbox MS_SENDER.
    On by default; PO_EMAIL_ENABLED=false turns it off.
    Env: MS_GRAPH_TENANT_ID, MS_GRAPH_CLIENT_ID, MS_GRAPH_CLIENT_SECRET (an Azure app registration
    with the Mail.Send application permission, admin-consented), EMAIL_FROM_ADDRESS (the mailbox to
    send from). The shorter MS_TENANT_ID, MS_CLIENT_ID, MS_CLIENT_SECRET, MS_SENDER work too.
    PO_EMAIL_ADMIN_ROLE (the Users table role that receives it, default "Admin").
    """

    GRAPH = "https://graph.microsoft.com/v1.0"

    def __init__(self, http=None):
        self.enabled = _env_flag("PO_EMAIL_ENABLED", default=True)
        self.admin_role = os.getenv("PO_EMAIL_ADMIN_ROLE", "Admin")
        # The MS_GRAPH_* / EMAIL_FROM_ADDRESS names are the ones Wootz's other Render services use
        self.tenant = _env_first("MS_GRAPH_TENANT_ID", "MS_TENANT_ID")
        self.client_id = _env_first("MS_GRAPH_CLIENT_ID", "MS_CLIENT_ID")
        self.client_secret = _env_first("MS_GRAPH_CLIENT_SECRET", "MS_CLIENT_SECRET")
        self.sender = _env_first("EMAIL_FROM_ADDRESS", "MS_SENDER")
        self._http = http
        self._token, self._token_expires = None, 0.0

    def _client(self):
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        return self._http

    async def _access_token(self):
        # App-only token (client credentials); reused until a minute before it expires
        if self._token and time.monotonic() < self._token_expires - 60:
            return self._token
        res = await self._client().post(
            f"https://login.microsoftonline.com/{self.tenant}/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "https://graph.microsoft.com/.default",
            },
        )
        if res.status_code != 200:
            raise RuntimeError(f"Microsoft sign-in failed ({res.status_code}): {res.text[:300]}")
        payload = res.json()
        self._token = payload["access_token"]
        self._token_expires = time.monotonic() + int(payload.get("expires_in", 3600))
        return self._token

    async def send(self, to, cc, subject, body):
        if not (self.tenant and self.client_id and self.client_secret and self.sender):
            raise RuntimeError(
                "Email is on but MS_GRAPH_TENANT_ID, MS_GRAPH_CLIENT_ID, MS_GRAPH_CLIENT_SECRET or EMAIL_FROM_ADDRESS is not set"
            )
        recipients = lambda emails: [{"emailAddress": {"address": e}} for e in emails]
        message = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": recipients(to),
        }
        if cc:
            message["ccRecipients"] = recipients(cc)
        res = await self._client().post(
            f"{self.GRAPH}/users/{self.sender}/sendMail",
            headers={"Authorization": f"Bearer {await self._access_token()}"},
            json={"message": message, "saveToSentItems": True},
        )
        if res.status_code != 202:
            raise RuntimeError(f"Microsoft Graph refused the email ({res.status_code}): {res.text[:300]}")


_mailer = None


def get_mailer():
    global _mailer
    if _mailer is None:
        _mailer = Mailer()
    return _mailer


def admin_emails(users, role):
    emails = []
    for user in users:
        email = _text(user.get(USER_EMAIL))
        if email and _text(user.get(USER_ROLE)).lower() == role.lower() and email not in emails:
            emails.append(email)
    return emails


def user_name(users, email):
    """The Users table name for an email, else the email itself."""
    for user in users:
        if _text(user.get(USER_EMAIL)).lower() == _text(email).lower() and _text(user.get(USER_NAME)):
            return _text(user.get(USER_NAME))
    return _text(email) or "a team member"


def submitted_email(po, submitted_by_name, units):
    """The "now in manufacturing" email: projects of what was published, and who published it."""
    projects = []
    for unit in units:
        if unit["project"] not in projects:
            projects.append(unit["project"])
    names = ", ".join(projects)
    verb = "is" if len(projects) == 1 else "are"
    # PO line items published: one per standalone assembly, one per child added to a group, one per
    # existing assembly added to (or changed on) this PO
    line_items = (
        sum(1 for u in units if u["kind"] == "standalone")
        + sum(u.get("childParts", 0) for u in units)
        + sum(1 for u in units if u["kind"] == "edit" and u.get("summary"))
    )
    subject = f"Published to Mfg: {names} ({line_items} line item{'' if line_items == 1 else 's'})"
    body = (
        "Hi team,\n\n"
        f"{names} {verb} now in manufacturing. Submitted by {submitted_by_name}\n\n"
        "Happy manufacturing!\n"
    )
    return subject, body


def parse_project_leads(value):
    """The PO's project leads column -> {project_key: {"name", "email"}}; unreadable entries are skipped."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else {}
        except ValueError:
            logger.warning("unreadable project leads: %r", value)
            return {}
    leads = {}
    for project, lead in (value or {}).items() if isinstance(value, dict) else ():
        email = _text(lead.get("email")) if isinstance(lead, dict) else ""
        if email:
            leads[project_key(project)] = {"name": _text(lead.get("admin")), "email": email}
    return leads


def project_lead_emails(units, leads, submitted_by_name):
    """
    One email per project lead, listing the assemblies of their projects added or updated in this
    publish. Returns ([(email, subject, body)], [projects with no lead]).
    """
    by_lead, missing = {}, []
    for unit in units:
        if not unit.get("summary"):
            continue
        lead = leads.get(project_key(unit["project"]))
        if not lead:
            if unit["project"] not in missing:
                missing.append(unit["project"])
            continue
        entry = by_lead.setdefault(lead["email"].lower(), {"lead": lead, "projects": {}})
        entry["projects"].setdefault(unit["project"], []).append(unit["summary"])

    emails = []
    for entry in by_lead.values():
        lead, projects = entry["lead"], entry["projects"]
        names = ", ".join(projects)
        first_name = lead["name"].split()[0] if lead["name"] else "there"
        sections = []
        for project, assemblies in projects.items():
            lines = []
            for a in assemblies:
                label = a["partNumber"] if not a["partName"] or a["partName"] == a["partNumber"] else f"{a['partNumber']} – {a['partName']}"
                lines.append(f"- {label} ({a['note']})")
            sections.append(f"Assemblies in {project}:\n" + "\n".join(lines))
        subject = f"You're the project lead for {names}"
        body = (
            f"Hi {first_name},\n\n"
            f"You have been assigned as the project lead for {names}.\n\n"
            + "\n\n".join(sections)
            + f"\n\nPublished to manufacturing by {submitted_by_name}.\n"
        )
        emails.append((lead["email"], subject, body))
    return emails, missing


# --- Pure helpers ---------------------------------------------------------------

def _text(value):
    return "" if value is None else str(value).strip()


def group_key(name):
    return _text(name).lower()


def to_date(value):
    """Glide date or ISO timestamp -> "YYYY-MM-DD" ("" when empty or unreadable)."""
    match = re.match(r"\d{4}-\d{2}-\d{2}", _text(value))
    return match.group(0) if match else ""


def parse_line_item(row):
    def flag(key):
        return bool(row.get(LI[key]))

    quantity = row.get(LI["quantity"])
    return {
        "rowId": row.get("$rowID"),
        "partNumber": _text(row.get(LI["partNumber"])),
        "partName": _text(row.get(LI["partName"])),
        "quantity": quantity if isinstance(quantity, (int, float)) and not isinstance(quantity, bool) else None,
        "category": _text(row.get(LI["category"])),
        "currentStatus": _text(row.get(LI["currentStatus"])),
        "partOfGroup": flag("partOfGroup"),
        "groupName": _text(row.get(LI["groupName"])),
        "groupMaster": flag("groupMaster"),
        "project": _text(row.get(LI["project"])),
        "drawing": row.get(LI["drawing"]),
        "drawings": row.get(LI["drawings"]),
        "rejected": flag("rejected"),
        "deferred": flag("deferred"),
        "addedAsAssembly": flag("addedAsAssembly"),
        "mfgStartDate": to_date(row.get(LI["mfgStartDate"])),
        "dispatchDate": to_date(row.get(LI["dispatchDate"])),
    }


def is_open(item):
    """Not rejected, deferred or already submitted."""
    return not (item["rejected"] or item["deferred"] or item["addedAsAssembly"])


def parse_projects(value):
    projects = []
    for name in _text(value).split(","):
        name = name.strip()
        if name and name not in projects:
            projects.append(name)
    return projects


def coerce_fields(fields):
    """Validates and normalises page-supplied fields. Raises ValueError on anything unexpected."""
    if not isinstance(fields, dict):
        raise ValueError("fields must be an object")
    out = {}
    for key, value in fields.items():
        if key not in EDITABLE_FIELDS:
            raise ValueError(f"field {key!r} cannot be edited")
        if key in STRING_FIELDS:
            out[key] = _text(value)
        elif key == "currentStatus":
            if value not in STATUSES:
                raise ValueError(f"status must be one of {', '.join(STATUSES)}")
            out[key] = value
        elif key in DATE_FIELDS:
            out[key] = to_date(value) or None
            if _text(value) and not out[key]:
                raise ValueError(f"{key} {value!r} is not a date")
        elif key in BOOL_FIELDS:
            out[key] = bool(value)
        else:  # quantity
            if value is None or _text(value) == "":
                out[key] = None
            else:
                try:
                    out[key] = float(value)
                except (TypeError, ValueError):
                    raise ValueError(f"quantity {value!r} is not a number")
                if out[key].is_integer():
                    out[key] = int(out[key])
    return out


def to_columns(fields):
    return {LI[key]: value for key, value in fields.items()}


def format_quantity(quantity):
    if isinstance(quantity, float) and quantity.is_integer():
        quantity = int(quantity)
    return str(quantity)


def is_blank(item):
    return not item["partNumber"] and not item["partName"] and item["quantity"] is None


def to_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(_text(value))
        except ValueError:
            return None
    return int(number) if number.is_integer() else number


def parse_attachment_ids(value):
    return [part.strip() for part in _text(value).split(",") if part.strip()]


# --- Existing assemblies -------------------------------------------------------------

def part_key(project, part_number):
    return (_text(project).lower(), _text(part_number).lower())


def drawing_file_number(url):
    """The drawing number a drawing's file is named after: ".../B-1.pdf" -> "B-1"."""
    from urllib.parse import unquote, urlparse

    name = unquote(urlparse(_text(url)).path.rsplit("/", 1)[-1])
    return re.sub(r"\.pdf$", "", name, flags=re.IGNORECASE)


def file_name_number(name):
    """The drawing number a stored file's name gives: "B-1.pdf" -> "B-1" (a plain name, not a link)."""
    return re.sub(r"\.pdf$", "", _text(name).strip(), flags=re.IGNORECASE)


def drawing_identity(project, assembly_part_number, part_number):
    """A drawing is the project + the assembly's part number (its Part number column) + its own number."""
    return (_text(project).lower(), _text(assembly_part_number).lower(), _text(part_number).lower())


def row_drawing_identity(row):
    assembly = row.get(DWG["partNumber"])
    # The drawing number is the old link's file name, exactly as before (a migrated row keeps it even when its
    # stored file name is a later update's). A row with no link (kept only in the secure store) is the assembly's
    # own drawing when it is typed Assembly (as a row without a file always was), else its stored file's name
    # (placeholders are stored as "<drawing number>.pdf"). A drawing without either is the assembly's own.
    own = drawing_file_number(row.get(DWG["drawing"]))
    if not own and _text(row.get(DWG["type"])).strip().lower() != DRAWING_TYPE_ASSEMBLY.lower():
        own = file_name_number(row.get(DWG["fileName"]))
    return drawing_identity(row.get(DWG["project"]), assembly, own or assembly)


# --- BOM tool (/fetch-drawings in main.py) --------------------------------------------

def link_drawing_number(url):
    """The BOM tool's drawing number from an old Drawing link: ".../B%201.pdf" -> "B%201" (left URL-encoded)."""
    if not url:
        return ""
    match = re.search(r"/([^/]+)\.pdf$", str(url), re.IGNORECASE)
    return match.group(1) if match else ""


def bom_drawing_entry(row, dv_on):
    """
    One All drawings row as the BOM tool lists it. The page only reads drawingNumber, and runs
    decodeURIComponent on it, so a name is sent URL-encoded like the old link's file name.

    A row with an old Drawing link is named by the link's file name, as before (switch on or off: a
    migrated row's stored name can be a later update's, which is not the drawing number Glide uses).
    A row kept only in the secure drawings store (DV shared fileId, no link) is named by its DV file
    name (before, it was listed with no name). dv_on is kept for the caller and no longer changes this.
    No file-service link is made here; the file id is passed on as is.
    """
    from urllib.parse import quote

    link = row.get(DWG["drawing"])
    file_id = _text(row.get(DWG["fileId"]))
    name = file_name_number(row.get(DWG["fileName"]))
    if file_id and name and not _text(link):
        number = quote(name, safe="")
    else:
        number = link_drawing_number(link)
    return {
        "project": row.get(DWG["project"]),
        "partNumber": row.get(DWG["partNumber"]),
        "partName": row.get(DWG["partName"]),
        "drawingLink": link,
        "drawingNumber": number,
        "fileId": file_id or None,
    }


def bom_drawing_rows(rows, project, part_number, dv_on):
    """The project + part's All drawings rows for the BOM tool (exact match, as before)."""
    return [
        bom_drawing_entry(row, dv_on)
        for row in rows
        if row.get(DWG["project"]) == project and row.get(DWG["partNumber"]) == part_number
    ]


def load_existing(projects, assemblies, children, drawings):
    """
    What is already in the PO's projects: standalone assemblies, and the children of package
    (group) assemblies. Cancelled assemblies are left out.
    Returns {"items": [...], "groups": [...]}; an item's quantity comes from its Assemblies row
    (standalone, falling back to its drawing) or its Child Parts row (children).
    """
    wanted = {p.lower() for p in projects}
    drawing_by_key = {}
    for row in drawings:
        drawing_by_key.setdefault(row_drawing_identity(row), row)

    items, groups = [], {}
    for row in assemblies:
        project = _text(row.get(ASM["project"]))
        if project.lower() not in wanted or _text(row.get(ASM["currentStatus"])).lower() == CANCELLED_STATUS.lower():
            continue
        part_number = _text(row.get(ASM["partNumber"]))
        part_name = _text(row.get(ASM["partName"]))
        details = {
            "currentStatus": _text(row.get(ASM["currentStatus"])),
            "mfgStartDate": to_date(row.get(ASM["mfgStartDate"])),
            "dispatchDate": to_date(row.get(ASM["dispatchDate"])),
        }
        if row.get(ASM["packageAssembly"]):
            own_drawing = drawing_by_key.get(drawing_identity(project, part_number, part_number)) or {}
            groups[part_key(project, part_number)] = {
                "key": f"g:{row.get('$rowID')}", "kind": "group",
                "name": part_name or part_number, "partNumber": part_number, "partName": part_name, "project": project,
                "rowId": row.get("$rowID"), "childCount": 0, "quantity": None,
                "drawingRowId": own_drawing.get("$rowID"), **details,
            }
            continue
        drawing = drawing_by_key.get(drawing_identity(project, part_number, part_number)) or {}
        items.append({
            "key": f"a:{row.get('$rowID')}", "kind": "assembly", "rowId": row.get("$rowID"),
            "project": project, "partNumber": part_number, "partName": part_name,
            "quantity": to_number(row.get(ASM["quantity"])) if to_number(row.get(ASM["quantity"])) is not None
            else to_number(drawing.get(DWG["quantity"])),
            "parent": "",
            "drawingRowId": drawing.get("$rowID"),
            "groupKey": None, **details,
        })

    for row in children:
        project = _text(row.get(CP["project"]))
        group = groups.get(part_key(project, row.get(CP["parentDrawingNumber"])))
        if not group:
            continue  # not a child of a group assembly in these projects
        group["childCount"] += 1
        part_number = _text(row.get(CP["drawingNumber"])) or _text(row.get(CP["partNumber"]))
        drawing = (drawing_by_key.get(drawing_identity(project, group["partNumber"], part_number))
                   or drawing_by_key.get(drawing_identity(project, part_number, part_number)) or {})
        items.append({
            "key": f"c:{row.get('$rowID')}", "kind": "child", "rowId": row.get("$rowID"),
            "project": project, "partNumber": part_number, "partName": _text(row.get(CP["description"])),
            "quantity": to_number(row.get(CP["quantity"])), "parent": group["name"],
            "drawingRowId": drawing.get("$rowID"),
            # A child has no status or dates of its own: it shows (and edits) its group's
            "groupKey": group["key"],
            "currentStatus": group["currentStatus"], "mfgStartDate": group["mfgStartDate"], "dispatchDate": group["dispatchDate"],
        })
    return {"items": items, "groups": list(groups.values())}


DETAIL_COLUMNS = ("currentStatus", "mfgStartDate", "dispatchDate")


def existing_mutations(item, quantity=None, part_name=None, remove=False, details=None):
    """
    Mutations that change an existing assembly, group or child: quantity, name, removal, or
    `details` ({currentStatus?, mfgStartDate?, dispatchDate?}, assemblies and groups only).
    """
    def set_cols(table, row_id, values):
        return {"kind": "set-columns-in-row", "tableName": table, "rowID": row_id, "columnValues": values}

    is_child = item["kind"] == "child"
    mutations = []
    if remove:
        if is_child:
            mutations.append({"kind": "delete-row", "tableName": CHILD_PARTS_TABLE, "rowID": item["rowId"]})
        else:
            mutations.append(set_cols(ASSEMBLIES_TABLE, item["rowId"], {ASM["currentStatus"]: CANCELLED_STATUS}))
        if item["drawingRowId"]:
            mutations.append(set_cols(DRAWINGS_TABLE, item["drawingRowId"], {DWG["currentStatus"]: CANCELLED_STATUS}))
        return mutations
    if quantity is not None and quantity != item["quantity"]:
        if is_child:
            mutations.append(set_cols(CHILD_PARTS_TABLE, item["rowId"], {CP["quantity"]: format_quantity(quantity)}))
        else:
            mutations.append(set_cols(ASSEMBLIES_TABLE, item["rowId"], {ASM["quantity"]: quantity}))
        if item["drawingRowId"]:
            mutations.append(set_cols(DRAWINGS_TABLE, item["drawingRowId"], {DWG["quantity"]: quantity}))
    if part_name is not None and _text(part_name) and _text(part_name) != item["partName"]:
        name = _text(part_name)
        if is_child:
            mutations.append(set_cols(CHILD_PARTS_TABLE, item["rowId"], {CP["description"]: name}))
        else:
            mutations.append(set_cols(ASSEMBLIES_TABLE, item["rowId"], {ASM["partName"]: name}))
        if item["drawingRowId"]:
            mutations.append(set_cols(DRAWINGS_TABLE, item["drawingRowId"], {DWG["partName"]: name}))
    changed = {k: v for k, v in (details or {}).items() if k in DETAIL_COLUMNS and v and v != item.get(k)}
    if changed and item["kind"] in ("assembly", "group"):
        mutations.append(set_cols(ASSEMBLIES_TABLE, item["rowId"], {ASM[k]: v for k, v in changed.items()}))
        if "currentStatus" in changed and item["drawingRowId"]:
            mutations.append(set_cols(DRAWINGS_TABLE, item["drawingRowId"], {DWG["currentStatus"]: changed["currentStatus"]}))
    return mutations


EMPTY_EXISTING = {"items": [], "groups": []}


def build_submit_plan(items, projects, existing=EMPTY_EXISTING, changes=(), poc="", leads=None, shipment_mode="",
                      companies=None):
    """
    Turns the PO's line items into Glide work.

    Returns (units, errors). Each unit is one standalone item or one group and carries every
    mutation it needs, including marking its line items as submitted, so a unit is either
    fully written or not written at all as long as it fits in one Glide call. Each unit also
    lists the drawings to add for it; those are written after the unit, since they need the
    new assembly's row id.
    `errors` is a list of {rowId, message}; the plan must not run when it is non-empty.

    Every line item is created as a new assembly (or child), even when its number is already in
    the project. `existing` (load_existing) only matters for groups: a group whose name matches an
    existing group assembly in its project adds its members to that assembly. `changes` are the
    page's edits to existing assemblies: [{"key", "quantity"?, "partName"?, "remove"?,
    "currentStatus"?, "mfgStartDate"?, "dispatchDate"?, "inPo"?}]; "inPo" (added to this PO with +)
    makes it part of the publish even with nothing changed. `poc` (the publisher's email) becomes
    the Internal POC of every assembly created. `leads` (parse_project_leads) sets the Project
    lead of every assembly created or updated, by project, `shipment_mode` (the PO's) their
    Shipment mode and `companies` (project_companies) their Company.
    """
    leads = leads or {}
    companies = companies or {}

    def lead_email(project):
        return (leads.get(project_key(project)) or {}).get("email", "")

    def po_fields(project):
        """Columns every assembly created or updated by this PO takes from it."""
        values = {}
        if lead_email(project):
            values[ASM["projectLead"]] = lead_email(project)
        if shipment_mode:
            values[ASM["shipmentMode"]] = shipment_mode
        if companies.get(project_key(project)):
            values[ASM["company"]] = companies[project_key(project)]
        return values

    def set_po_fields(row_id, project):
        values = po_fields(project)
        if not values or not row_id:
            return []
        return [{"kind": "set-columns-in-row", "tableName": ASSEMBLIES_TABLE, "rowID": row_id, "columnValues": values}]

    existing_by_key = {i["key"]: i for i in existing["items"]}
    existing_by_key.update({g["key"]: g for g in existing["groups"] if "key" in g})
    existing_groups = {}
    for g in existing["groups"]:
        existing_groups.setdefault(part_key(g["project"], g["name"]), g)
        existing_groups.setdefault(part_key(g["project"], g["partNumber"]), g)

    open_items = [i for i in items if is_open(i)]
    masters = {}
    for item in open_items:
        if item["groupMaster"] and item["groupName"]:
            masters.setdefault(group_key(item["groupName"]), item)

    errors = []
    # Every PO item is created as a new assembly, even if its number is already in the project:
    # the user removes duplicates on the page
    standalone, groups = [], {}
    for item in open_items:
        if item["groupMaster"] or is_blank(item):
            continue
        if item["partOfGroup"] and item["groupName"]:
            groups.setdefault(group_key(item["groupName"]), []).append(item)
        else:
            standalone.append(item)

    def check_project(item):
        if not item["project"]:
            errors.append({"rowId": item["rowId"], "message": "Select the project to add this item to"})
        elif projects and item["project"] not in projects:
            errors.append({"rowId": item["rowId"], "message": f"Project \"{item['project']}\" is not on this PO"})

    def check_required(item):
        if not item["partNumber"]:
            errors.append({"rowId": item["rowId"], "message": "Assembly number is required"})
        if item["quantity"] is None or item["quantity"] <= 0:
            errors.append({"rowId": item["rowId"], "message": "Quantity is required"})
        check_project(item)
        if not item["mfgStartDate"]:
            errors.append({"rowId": item["rowId"], "message": "Mfg start date is required"})
        if not item["dispatchDate"]:
            errors.append({"rowId": item["rowId"], "message": "Dispatch date is required"})

    for item in standalone:
        check_required(item)

    for key, members in groups.items():
        for item in members:
            check_required(item)
        member_projects = {m["project"] for m in members if m["project"]}
        if len(member_projects) > 1:
            name = members[0]["groupName"]
            for item in members:
                errors.append({
                    "rowId": item["rowId"],
                    "message": f"All items in \"{name}\" must go to the same project",
                })

    edits = []
    for change in changes:
        item = existing_by_key.get(change.get("key"))
        if not item:
            continue  # gone since the page loaded
        details = {}
        if change.get("currentStatus"):
            if change["currentStatus"] not in STATUSES:
                errors.append({"rowId": item["key"], "message": f"Status must be one of {', '.join(STATUSES)}"})
                continue
            details["currentStatus"] = change["currentStatus"]
        for key in ("mfgStartDate", "dispatchDate"):
            if change.get(key):
                details[key] = to_date(change[key])
                if not details[key]:
                    errors.append({"rowId": item["key"], "message": f"{key} {change[key]!r} is not a date"})
        quantity = change.get("quantity")
        if quantity is not None:
            quantity = to_number(quantity)
            if quantity is None or quantity <= 0:
                errors.append({"rowId": item["key"], "message": "Quantity must be a number above 0"})
                continue
        edits.append((item, quantity, change.get("partName"), bool(change.get("remove")), details, bool(change.get("inPo"))))

    if errors:
        return [], errors

    def mark_submitted(row_id, project):
        return {
            "kind": "set-columns-in-row",
            "tableName": LINE_ITEMS_TABLE,
            "rowID": row_id,
            "columnValues": {LI["addedAsAssembly"]: True, LI["project"]: project},
        }

    def assembly_row(project, part_number, part_name, package, source, quantity):
        values = {
            ASM["project"]: project,
            ASM["partNumber"]: part_number,
            ASM["partName"]: part_name,
            ASM["packageAssembly"]: package,
        }
        if quantity is not None:
            values[ASM["quantity"]] = quantity
        if poc:
            values[ASM["internalPoc"]] = poc
        values.update(po_fields(project))
        if source:
            values[ASM["extractedRowId"]] = source["rowId"]
            if source["category"]:
                values[ASM["category"]] = source["category"]
            values[ASM["currentStatus"]] = source["currentStatus"] or CURRENT_STATUS
            if source["drawing"]:
                values[ASM["drawing"]] = source["drawing"]
            if source["drawings"]:
                values[ASM["drawings"]] = source["drawings"]
            for key in ("mfgStartDate", "dispatchDate"):
                if source.get(key):
                    values[ASM[key]] = source[key]
        else:
            values[ASM["currentStatus"]] = CURRENT_STATUS
        return {"kind": "add-row-to-table", "tableName": ASSEMBLIES_TABLE, "columnValues": values}

    def drawing(project, part_number, part_name, quantity, source, kind=DRAWING_TYPE_ASSEMBLY, assembly_part_number=None):
        return {
            "project": project,
            "partNumber": part_number,  # names the file
            "assemblyPartNumber": assembly_part_number or part_number,  # goes in the Part number column
            "partName": part_name,
            "quantity": quantity,
            "currentStatus": (source and source["currentStatus"]) or CURRENT_STATUS,
            "type": kind,
        }

    units = []

    for item, quantity, part_name, remove, details, in_po in edits:
        mutations = existing_mutations(item, quantity=quantity, part_name=part_name, remove=remove, details=details)
        changed = bool(mutations)
        if not remove and (changed or in_po):
            # The assembly (or a child's group) is part of this publish, so it gets the project's lead
            # and the PO's shipment mode
            if item["kind"] == "child":
                group = existing_by_key.get(item.get("groupKey"))
                mutations += set_po_fields(group and group["rowId"], item["project"])
            else:
                mutations += set_po_fields(item["rowId"], item["project"])
        if mutations:
            units.append({
                "kind": "edit",
                "project": item["project"],
                "label": item["partNumber"],
                "rowIds": [],
                "removal": remove,
                "unchanged": not remove and not changed,  # added to this PO with + and not edited
                "quantityUpdate": not remove and quantity is not None and quantity != item["quantity"],
                "detailsUpdate": not remove and any(details.get(k) and details[k] != item.get(k) for k in DETAIL_COLUMNS),
                "mutations": mutations,
                "drawings": [],
                "summary": None if remove else {
                    "partNumber": item["partNumber"],
                    "partName": _text(part_name) or item["partName"],
                    "note": f"qty {format_quantity(quantity if quantity is not None else item['quantity'])}"
                    + (", updated" if changed else ""),
                },
            })

    for item in standalone:
        units.append({
            "kind": "standalone",
            "project": item["project"],
            "label": item["partNumber"],
            "rowIds": [item["rowId"]],
            "mutations": [
                assembly_row(item["project"], item["partNumber"], item["partName"], False, item, item["quantity"]),
                mark_submitted(item["rowId"], item["project"]),
            ],
            "drawings": [drawing(item["project"], item["partNumber"], item["partName"], item["quantity"], item)],
            "summary": {"partNumber": item["partNumber"], "partName": item["partName"],
                        "note": f"qty {format_quantity(item['quantity'])}"},
        })

    for key, members in groups.items():
        master = masters.get(key)
        name = members[0]["groupName"]
        project = members[0]["project"]
        target = existing_groups.get(part_key(project, name))
        if target:
            # The group already exists in this project: its members become more of its children
            part_number, part_name = target["partNumber"], target["name"]
            mutations, first_item = set_po_fields(target["rowId"], project), target["childCount"] + 1
        else:
            # The group's assembly number and name are both the name shown on the page
            part_number = part_name = name
            source = dict(master or {"rowId": None, "category": "", "drawing": None, "drawings": None})
            source.update({
                "currentStatus": members[0]["currentStatus"] or CURRENT_STATUS,
                "mfgStartDate": next((m["mfgStartDate"] for m in members if m["mfgStartDate"]), ""),
                "dispatchDate": next((m["dispatchDate"] for m in members if m["dispatchDate"]), ""),
            })
            mutations, first_item = [assembly_row(project, part_number, part_name, True, source, 1)], 1
        for index, item in enumerate(members, start=first_item):
            mutations.append({
                "kind": "add-row-to-table",
                "tableName": CHILD_PARTS_TABLE,
                "columnValues": {
                    CP["partNumber"]: item["partNumber"],
                    CP["parentDrawingNumber"]: part_number,
                    CP["drawingNumber"]: item["partNumber"],
                    CP["quantity"]: format_quantity(item["quantity"]),
                    CP["project"]: project,
                    CP["description"]: item["partName"],
                    CP["itemNumber"]: index,
                },
            })
        row_ids = [m["rowId"] for m in members]
        if master:
            row_ids.append(master["rowId"])
        mutations.extend(mark_submitted(row_id, project) for row_id in row_ids)
        child_drawings = [
            drawing(project, item["partNumber"], item["partName"], item["quantity"], item, DRAWING_TYPE_PART, part_number)
            for item in members
        ]
        units.append({
            "kind": "existing-group" if target else "group",
            "project": project,
            "label": part_number,
            "rowIds": row_ids,
            "childParts": len(members),
            "mutations": mutations,
            # The group's own drawing (new groups only), then one per child, all linked to the group's assembly row
            "drawings": child_drawings if target else [drawing(project, part_number, part_name, 1, members[0])] + child_drawings,
            "fixedAssemblyRowId": target["rowId"] if target else None,
            "summary": {
                "partNumber": part_number, "partName": part_name,
                "note": f"{len(members)} part{'' if len(members) == 1 else 's'} added" if target
                else f"group of {len(members)} part{'' if len(members) == 1 else 's'}",
            },
        })

    return units, []


def plan_drawings(units, existing_rows):
    """
    Decides, for each unit's drawings, whether to add a row or update the existing one (same
    project, assembly part number and drawing number). Sets unit["drawingJobs"] and returns the
    jobs that need a PDF. The same drawing twice in one submit is made once.
    """
    existing = {}
    for row in existing_rows:
        existing.setdefault(row_drawing_identity(row), row.get("$rowID"))
    seen = set()
    new_jobs = []
    for unit in units:
        unit["drawingJobs"] = []
        for spec in unit["drawings"]:
            key = drawing_identity(spec["project"], spec["assemblyPartNumber"], spec["partNumber"])
            if key in seen:
                continue
            seen.add(key)
            job = {"spec": spec, "existingRowId": existing.get(key), "file": None}
            unit["drawingJobs"].append(job)
            if not job["existingRowId"]:
                new_jobs.append(job)
    return new_jobs


def drawing_mutation(job, assembly_row_id):
    spec = job["spec"]
    values = {DWG["currentStatus"]: spec["currentStatus"]}
    if spec["quantity"] is not None:
        values[DWG["quantity"]] = spec["quantity"]
    if job["existingRowId"]:
        return {"kind": "set-columns-in-row", "tableName": DRAWINGS_TABLE, "rowID": job["existingRowId"], "columnValues": values}
    values.update({
        DWG["partNumber"]: spec["assemblyPartNumber"],
        DWG["project"]: spec["project"],
        DWG["partName"]: spec["partName"],
        DWG["type"]: spec["type"],
    })
    # The placeholder file: a link in "drawing" (Cloudinary) or a file id + name (secure store)
    values.update(job["file"] or {})
    if assembly_row_id:
        values[DWG["assemblyRowId"]] = assembly_row_id
    return {"kind": "add-row-to-table", "tableName": DRAWINGS_TABLE, "columnValues": values}


def process_mutations(units, added_by, added_at):
    """The default process rows for every assembly created (standalone or new group), none for edits."""
    mutations = []
    for unit in units:
        if unit["kind"] not in ("standalone", "group"):
            continue
        for name, phase in DEFAULT_PROCESSES:
            values = {
                PROC["name"]: name,
                PROC["phase"]: phase,
                PROC["assembly"]: unit["label"],  # the assembly number
                PROC["project"]: unit["project"],
                PROC["addedAt"]: added_at,
            }
            if added_by:
                values[PROC["addedBy"]] = added_by
            mutations.append({"kind": "add-row-to-table", "tableName": PROCESS_ASSEMBLY_TABLE, "columnValues": values})
    return mutations


def project_key(name):
    """Project names compared ignoring case and repeated spaces."""
    return " ".join(_text(name).lower().split())


def project_row_name(row):
    """An All projects row's project name: Company and Sequence, e.g. "Unnati 185"."""
    sequence = row.get(PROJECT_SEQUENCE)
    if isinstance(sequence, float) and sequence.is_integer():
        sequence = int(sequence)
    return f"{_text(row.get(PROJECT_COMPANY))} {_text(sequence)}".strip()


def project_companies(project_rows, projects):
    """
    Each project's company, e.g. "Imperial 2.1" -> "Imperial": from its All projects row, else the
    name without its last word (the sequence).
    """
    by_name = {project_key(project_row_name(row)): _text(row.get(PROJECT_COMPANY)) for row in project_rows}
    companies = {}
    for project in projects:
        company = by_name.get(project_key(project))
        if not company:
            words = _text(project).split()
            company = " ".join(words[:-1]) if len(words) > 1 else ""
        if company:
            companies[project_key(project)] = company
    return companies


def project_visibility_mutations(project_rows, projects):
    """Turns Browser Visibility on for each project; returns (mutations, names not found)."""
    by_name = {}
    for row in project_rows:
        by_name.setdefault(project_key(project_row_name(row)), row)
    mutations, missing = [], []
    for project in projects:
        row = by_name.get(project_key(project))
        if row is None:
            missing.append(project)
        elif row.get(PROJECT_BROWSER_VISIBILITY) is not True:
            mutations.append({
                "kind": "set-columns-in-row", "tableName": ALL_PROJECTS_TABLE, "rowID": row.get("$rowID"),
                "columnValues": {PROJECT_BROWSER_VISIBILITY: True},
            })
    return mutations, missing


def batch_units(units):
    """Packs whole units into Glide calls of at most MAX_MUTATIONS_PER_CALL mutations."""
    batches, current, size = [], [], 0
    for unit in units:
        n = len(unit["mutations"])
        if current and size + n > MAX_MUTATIONS_PER_CALL:
            batches.append(current)
            current, size = [], 0
        current.append(unit)
        size += n
    if current:
        batches.append(current)
    return batches


# --- Shipment lots ----------------------------------------------------------------
#
# Every assembly has at least one row in Glide's Shipment Lot table. This section only reads the
# units a publish has already written to the Assemblies table and copies their values to the lots;
# nothing above depends on it, and a failure here never fails the publish.

SHIPMENT_LOTS_TABLE = "native-table-79aedb50-b64f-4daf-9698-b0a55bbf87ed"
LOT = {
    "lotNumber": "Name",
    "assemblyRowId": "Yt5WJ",
    "quantity": "XdyH3",
    "dispatchDate": "9PH8P",
    "shipmentMode": "pAR0S",
    "currentStatus": "wWAls",
    "createdBy": "qe2GI",
    "createdAt": "LO6J6",
    "project": "hpvLU",
    "partName": "0zYan",
    "partNumber": "OxqJJ",
}
FIRST_LOT_NUMBER = "1"  # the Lot Number column is text
# Columns a lot copies from its assembly
LOT_COPIED_FIELDS = ("quantity", "dispatchDate", "shipmentMode", "currentStatus", "project", "partName", "partNumber")


def lot_values(assembly_values):
    """The lot columns for a set of Assemblies columns; columns a lot does not have are left out."""
    return {LOT[key]: assembly_values[ASM[key]] for key in LOT_COPIED_FIELDS if ASM[key] in assembly_values}


def new_lot_mutations(units, created_by, created_at):
    """Lot 1 for every assembly created (standalone or new group). Child parts have no lots."""
    mutations = []
    for unit in units:
        if unit["kind"] not in ("standalone", "group") or not unit.get("assemblyRowId"):
            continue
        # A new assembly's own row is its unit's first mutation
        values = lot_values(unit["mutations"][0]["columnValues"])
        values.update({
            LOT["lotNumber"]: FIRST_LOT_NUMBER,
            LOT["assemblyRowId"]: unit["assemblyRowId"],
            LOT["createdAt"]: created_at,
        })
        if created_by:
            values[LOT["createdBy"]] = created_by
        mutations.append({"kind": "add-row-to-table", "tableName": SHIPMENT_LOTS_TABLE, "columnValues": values})
    return mutations


def edited_lot_values(units):
    """{assembly row id: {"label", "values"}} for the existing assemblies whose lot columns were edited."""
    edited = {}
    for unit in units:
        for m in unit["mutations"]:
            if m["kind"] != "set-columns-in-row" or m["tableName"] != ASSEMBLIES_TABLE:
                continue
            values = lot_values(m["columnValues"])
            if values:
                entry = edited.setdefault(m["rowID"], {"label": unit["label"], "values": {}})
                entry["values"].update(values)
    return edited


def edited_lot_mutations(edited, lots):
    """
    Copies edits to an assembly's lot when it has exactly one. Returns (mutations, labels of the
    assemblies left alone because they have several lots, labels of those with no lot).
    """
    by_assembly = {}
    for lot in lots:
        by_assembly.setdefault(lot.get(LOT["assemblyRowId"]), []).append(lot)
    mutations, several, without = [], [], []
    for assembly_row_id, entry in edited.items():
        own = by_assembly.get(assembly_row_id, [])
        if len(own) != 1:
            (several if own else without).append(entry["label"])
            continue
        mutations.append({
            "kind": "set-columns-in-row", "tableName": SHIPMENT_LOTS_TABLE, "rowID": own[0]["$rowID"],
            "columnValues": entry["values"],
        })
    return mutations, several, without


async def write_shipment_lots(glide, units, created_by):
    """Writes the lots for the units already published. Returns warnings; never raises."""
    warnings = []
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        new_lots = new_lot_mutations(units, created_by, created_at)
        if new_lots:
            await glide.mutate(new_lots)
    except Exception as e:
        logger.exception("po-assemblies shipment lots create failed")
        labels = ", ".join(u["label"] for u in units if u["kind"] in ("standalone", "group"))
        warnings.append(f"The assemblies were created, but adding their Shipment Lot failed. Check the Shipment Lots of {labels}: {e}")
    try:
        edited = edited_lot_values(units)
        if edited:
            mutations, several, without = edited_lot_mutations(edited, await glide.query(SHIPMENT_LOTS_TABLE))
            if mutations:
                await glide.mutate(mutations)
            if several:
                warnings.append(f"These assemblies have more than one Shipment Lot, so their Shipment Lots were not changed: {', '.join(several)}")
            if without:
                logger.warning("po-assemblies: edited assemblies without a Shipment Lot: %s", ", ".join(without))
    except Exception as e:
        logger.exception("po-assemblies shipment lots update failed")
        warnings.append(f"The assemblies were updated, but updating their Shipment Lots failed: {e}")
    return warnings


# --- Routes -------------------------------------------------------------------

router = APIRouter(prefix="/po-assemblies")

# Serialises saves and submits per PO, so a submit never runs between two halves of a save
_locks = {}
# Row ids known to belong to each PO, so a save cannot touch another PO's rows
_owned = {}


def _lock(po_row_id):
    return _locks.setdefault(po_row_id, asyncio.Lock())


def _error(status, message, **extra):
    return JSONResponse(status_code=status, content={"error": message, **extra})


async def _load_items(glide, po_row_id):
    rows = await glide.query(LINE_ITEMS_TABLE)
    items = [parse_line_item(r) for r in rows if r.get(LI["poRowId"]) == po_row_id]
    _owned[po_row_id] = {i["rowId"] for i in items}
    return items


async def _load_po(glide, po_row_id):
    rows = await glide.query(PO_TABLE)
    return next((r for r in rows if r.get("$rowID") == po_row_id), None)


async def _load_existing(glide, po):
    projects = parse_projects(po.get(PO_PROJECTS))
    if not projects:
        return EMPTY_EXISTING, []
    assemblies, children, drawings = await asyncio.gather(
        glide.query(ASSEMBLIES_TABLE), glide.query(CHILD_PARTS_TABLE), glide.query(DRAWINGS_TABLE)
    )
    return load_existing(projects, assemblies, children, drawings), drawings


async def _owns(glide, po_row_id, row_ids):
    if row_ids <= _owned.get(po_row_id, set()):
        return True
    await _load_items(glide, po_row_id)
    return row_ids <= _owned[po_row_id]


@router.get("/{po_row_id}")
async def get_po_assemblies(po_row_id: str, glide: GlideClient = Depends(get_glide)):
    started = time.monotonic()
    try:
        items, po = await asyncio.gather(_load_items(glide, po_row_id), _load_po(glide, po_row_id))
        if po is None:
            return _error(404, "Purchase order not found")
        existing, _ = await _load_existing(glide, po)
    except httpx.HTTPError as e:
        logger.exception("po-assemblies load failed")
        return _error(502, f"Could not load from Glide: {e}")

    open_items = [i for i in items if is_open(i)]
    groups = [
        {"name": i["groupName"], "partNumber": i["partNumber"], "rowId": i["rowId"], "project": i["project"], "existing": False}
        for i in open_items if i["groupMaster"] and i["groupName"]
    ] + [
        {"name": g["name"], "partNumber": g["partNumber"], "rowId": g["rowId"], "project": g["project"], "existing": True}
        for g in existing["groups"]
    ]
    rows = [
        {key: i[key] for key in (
            "rowId", "partNumber", "partName", "quantity", "partOfGroup", "groupName", "project", "category",
            "currentStatus", "mfgStartDate", "dispatchDate",
        )}
        for i in open_items if not i["groupMaster"]
    ]
    logger.info("po-assemblies %s: %d rows, %d groups in %.2fs", po_row_id, len(rows), len(groups), time.monotonic() - started)
    return {
        "po": {
            "rowId": po_row_id,
            "poNumber": _text(po.get(PO_NUMBER)),
            "customer": _text(po.get(PO_CUSTOMER)),
            "accepted": bool(po.get(PO_ACCEPTED)),
            "attachmentIds": parse_attachment_ids(po.get(PO_ATTACHMENT_IDS)),
            "emailBody": _text(po.get(PO_BODY)),
        },
        "projects": parse_projects(po.get(PO_PROJECTS)),
        "statuses": list(STATUSES),
        "groups": groups,
        "rows": rows,
        "existing": [
            {key: i[key] for key in (
                "key", "kind", "project", "partNumber", "partName", "quantity", "parent",
                "groupKey", "currentStatus", "mfgStartDate", "dispatchDate",
            )}
            for i in existing["items"]
        ],
        "existingGroups": [
            {key: g[key] for key in ("key", "name", "project", "currentStatus", "mfgStartDate", "dispatchDate")}
            for g in existing["groups"]
        ],
        "submittedCount": sum(1 for i in items if i["addedAsAssembly"] and not i["groupMaster"]),
    }


# --- Attachments ------------------------------------------------------------------

DRIVE_FILE_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
MAX_ATTACHMENT_BYTES = 30 * 1024 * 1024
ATTACHMENT_IDS_TTL_S = 300


# Leading bytes of the file types the page can show
FILE_SIGNATURES = (
    (b"%PDF", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def sniff_content_type(data, declared):
    """Drive often labels files application/octet-stream; trust the file's own bytes instead."""
    head = data[:1024]
    if b"%PDF" in head:  # a PDF may start with a few junk bytes before its header
        return "application/pdf"
    for signature, content_type in FILE_SIGNATURES:
        if head.startswith(signature):
            return content_type
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return declared


class DriveDownloader:
    """Downloads a Google Drive file shared as "anyone with the link"."""

    def __init__(self):
        self._client = None

    async def download(self, file_id):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=60.0, follow_redirects=True)
        url = f"https://drive.google.com/uc?export=download&id={file_id}"
        async with self._client.stream("GET", url) as res:
            res.raise_for_status()
            content_type = res.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
            if content_type == "text/html":
                # Drive answers with a sign-in or warning page when the file is not public
                raise ValueError("The file is not shared as \"anyone with the link\"")
            data = bytearray()
            async for chunk in res.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_ATTACHMENT_BYTES:
                    raise ValueError("The file is larger than 30 MB")
        return bytes(data), content_type


_downloader = None


def get_downloader():
    global _downloader
    if _downloader is None:
        _downloader = DriveDownloader()
    return _downloader


# PO row id -> (loaded at, attachment ids), so opening each tab doesn't re-read the PO table
_attachment_ids = {}


async def _serve_drive_file(file_id, downloader, what):
    try:
        data, content_type = await downloader.download(file_id)
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("%s failed: %s", what, e)
        return _error(502, f"Could not download the attachment: {e}")
    return Response(
        content=data, media_type=sniff_content_type(data, content_type), headers={"Cache-Control": "private, max-age=600"}
    )


@router.get("/files/{file_id}")
async def get_drive_file(file_id: str, downloader=Depends(get_downloader)):
    """A Drive file by its id, for the standalone viewer (po-attachments.html?ids=...)."""
    if not DRIVE_FILE_ID.match(file_id):
        return _error(404, "Attachment not found")
    return await _serve_drive_file(file_id, downloader, f"file {file_id}")


@router.get("/{po_row_id}/attachment-ids")
async def get_attachment_ids(po_row_id: str, glide: GlideClient = Depends(get_glide)):
    """The PO's Drive attachment ids, for the standalone viewer (po-attachments.html?po=...)."""
    try:
        po = await _load_po(glide, po_row_id)
    except httpx.HTTPError as e:
        return _error(502, f"Could not load from Glide: {e}")
    if po is None:
        return _error(404, "Purchase order not found")
    return {"attachmentIds": parse_attachment_ids(po.get(PO_ATTACHMENT_IDS))}


@router.get("/{po_row_id}/attachments/{index}")
async def get_attachment(
    po_row_id: str, index: int, glide: GlideClient = Depends(get_glide), downloader=Depends(get_downloader)
):
    """The PO's index-th attachment, served from here so the page can render (and zoom, copy from) it itself."""
    cached = _attachment_ids.get(po_row_id)
    if cached and time.monotonic() - cached[0] < ATTACHMENT_IDS_TTL_S:
        ids = cached[1]
    else:
        try:
            po = await _load_po(glide, po_row_id)
        except httpx.HTTPError as e:
            return _error(502, f"Could not load from Glide: {e}")
        if po is None:
            return _error(404, "Purchase order not found")
        ids = parse_attachment_ids(po.get(PO_ATTACHMENT_IDS))
        _attachment_ids[po_row_id] = (time.monotonic(), ids)
    if not 0 <= index < len(ids) or not DRIVE_FILE_ID.match(ids[index]):
        return _error(404, "Attachment not found")
    return await _serve_drive_file(ids[index], downloader, f"attachment {index} of {po_row_id}")


@router.post("/{po_row_id}/save")
async def save_po_assemblies(po_row_id: str, request: Request, glide: GlideClient = Depends(get_glide)):
    """
    Body: {"updates": [{"rowId", "fields"}], "creates": [{"tempId", "fields"}]}
    Returns {"created": {tempId: rowId}}.
    """
    try:
        body = await request.json()
        updates = [(u["rowId"], coerce_fields(u.get("fields", {}))) for u in body.get("updates", [])]
        creates = [(c["tempId"], coerce_fields(c.get("fields", {}))) for c in body.get("creates", [])]
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return _error(400, f"Invalid save request: {e}")

    async with _lock(po_row_id):
        try:
            if updates and not await _owns(glide, po_row_id, {row_id for row_id, _ in updates}):
                return _error(403, "Some rows do not belong to this purchase order")

            mutations = [
                {"kind": "set-columns-in-row", "tableName": LINE_ITEMS_TABLE, "rowID": row_id, "columnValues": to_columns(fields)}
                for row_id, fields in updates if fields
            ]
            for _, fields in creates:
                values = {LI["poRowId"]: po_row_id, LI["currentStatus"]: CURRENT_STATUS}
                values.update(to_columns(fields))
                mutations.append({"kind": "add-row-to-table", "tableName": LINE_ITEMS_TABLE, "columnValues": values})

            results = await glide.mutate(mutations) if mutations else []
        except httpx.HTTPError as e:
            logger.exception("po-assemblies save failed")
            return _error(502, f"Could not save to Glide: {e}")

        created = {}
        for (temp_id, _), result in zip(creates, results[len(mutations) - len(creates):]):
            created[temp_id] = result.get("rowID")
            _owned.setdefault(po_row_id, set()).add(result.get("rowID"))
    return {"created": created}


# Placeholder PDFs uploaded at the same time
UPLOAD_CONCURRENCY = 4


async def _upload_placeholders(uploader, jobs, user=None):
    limit = asyncio.Semaphore(UPLOAD_CONCURRENCY)

    async def upload(job):
        spec = job["spec"]
        async with limit:
            data = await asyncio.to_thread(placeholder_pdf, spec["partNumber"], spec["partName"])
            job["file"] = await uploader.upload_pdf(spec["project"], spec["partNumber"], data, user=user or None)

    await asyncio.gather(*(upload(job) for job in jobs))


@router.post("/{po_row_id}/submit")
async def submit_po_assemblies(
    po_row_id: str,
    request: Request,
    glide: GlideClient = Depends(get_glide),
    uploader=Depends(get_uploader),
    mailer=Depends(get_mailer),
):
    """
    Body (optional): {"user": "<email of the person submitting>",
                      "existingChanges": [{"key", "quantity"?, "partName"?, "remove"?}]}.
    Order: placeholder PDFs are uploaded first, so a storage failure writes nothing to Glide. Then
    each batch of assemblies, child parts and line-item marks; then the drawings (they need the new
    assemblies' row ids) and the PO approval; then the email.
    """
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    submitted_by = _text(body.get("user"))
    changes = body.get("existingChanges") or []
    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
        return _error(400, "existingChanges must be a list of objects")

    async with _lock(po_row_id):
        try:
            items, po, project_rows = await asyncio.gather(
                _load_items(glide, po_row_id), _load_po(glide, po_row_id), glide.query(ALL_PROJECTS_TABLE)
            )
            if po is None:
                return _error(404, "Purchase order not found")
            existing, existing_drawings = await _load_existing(glide, po)
        except httpx.HTTPError as e:
            logger.exception("po-assemblies submit load failed")
            return _error(502, f"Could not load from Glide: {e}")

        leads = parse_project_leads(po.get(PO_PROJECT_LEADS))
        po_projects = parse_projects(po.get(PO_PROJECTS))
        units, errors = build_submit_plan(
            items, po_projects, existing, changes, poc=submitted_by, leads=leads,
            shipment_mode=_text(po.get(PO_SHIPMENT_MODE)), companies=project_companies(project_rows, po_projects),
        )
        if errors:
            return _error(400, "Fix the highlighted rows before submitting", rowErrors=errors)
        if not units:
            return _error(400, "Nothing to submit")

        new_jobs = plan_drawings(units, existing_drawings)
        try:
            await _upload_placeholders(uploader, new_jobs, user=submitted_by)
        except Exception as e:
            logger.exception("po-assemblies placeholder upload failed")
            return _error(502, f"Could not create the placeholder drawings, nothing was submitted: {e}")

        done, failure = [], None
        for batch in batch_units(units):
            try:
                results = await glide.mutate([m for unit in batch for m in unit["mutations"]])
            except httpx.HTTPError as e:
                logger.exception("po-assemblies submit failed after %d units", len(done))
                failure = (
                    f"Glide stopped the submit after {len(done)} of {len(units)} assemblies: {e}. "
                    "Reload the page: submitted items disappear from the table, the rest can be submitted again."
                )
                break
            offset = 0
            for unit in batch:
                # A new group's or standalone's assembly row is its first mutation
                if unit.get("fixedAssemblyRowId"):
                    unit["assemblyRowId"] = unit["fixedAssemblyRowId"]
                elif unit["kind"] in ("standalone", "group") and offset < len(results):
                    unit["assemblyRowId"] = (results[offset] or {}).get("rowID")
                offset += len(unit["mutations"])
            done.extend(batch)

        warnings = []
        follow_up = [drawing_mutation(job, unit.get("assemblyRowId")) for unit in done for job in unit["drawingJobs"]]
        if done and not failure:
            follow_up.append({
                "kind": "set-columns-in-row",
                "tableName": PO_TABLE,
                "rowID": po_row_id,
                "columnValues": {
                    PO_ACCEPTED: True,
                    PO_APPROVED_BY: submitted_by,
                    PO_APPROVED_AT: datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                },
            })
        drawings_ok = True
        if follow_up:
            try:
                await glide.mutate(follow_up)
            except httpx.HTTPError as e:
                logger.exception("po-assemblies drawings / PO approval failed")
                drawings_ok = False
                warnings.append(f"The assemblies were created, but adding their drawings or approving the PO failed: {e}")

        # Default processes for the new assemblies, and the projects made visible in the browser
        process_rows = 0
        if done:
            now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            processes = process_mutations(done, submitted_by, now)
            touched = []
            for unit in done:
                if unit["project"] not in touched:
                    touched.append(unit["project"])
            try:
                visibility, missing = project_visibility_mutations(project_rows, touched)
                if missing:
                    warnings.append(f"Not found in All projects, so Browser Visibility was not set: {', '.join(missing)}")
                if processes or visibility:
                    await glide.mutate(processes + visibility)
                process_rows = len(processes)
            except httpx.HTTPError as e:
                logger.exception("po-assemblies process rows / project visibility failed")
                warnings.append(f"The assemblies were created, but adding their processes or showing the project failed: {e}")

        if done:
            warnings.extend(await write_shipment_lots(glide, done, submitted_by))

        email_sent, lead_emails_sent = False, 0
        if done and not failure:
            users = []
            if mailer.enabled:
                try:
                    users = await glide.query(USERS_TABLE)
                    to = admin_emails(users, mailer.admin_role)
                    cc = [submitted_by] if submitted_by and submitted_by not in to else []
                    if to or cc:
                        subject, text = submitted_email(po, user_name(users, submitted_by), done)
                        await mailer.send(to or cc, cc if to else [], subject, text)
                        email_sent = True
                except Exception as e:
                    logger.exception("po-assemblies email failed")
                    warnings.append(f"The notification email could not be sent: {e}")

            # One email to each project lead, listing their project's assemblies
            lead_mails, no_lead = project_lead_emails(done, leads, user_name(users, submitted_by))
            if no_lead:
                warnings.append(f"No project lead on the PO for {', '.join(no_lead)}, so none was set")
            for lead, subject, text in lead_mails if mailer.enabled else ():
                try:
                    await mailer.send([lead], [], subject, text)
                    lead_emails_sent += 1
                except Exception as e:
                    logger.exception("po-assemblies project lead email failed")
                    warnings.append(f"The project lead email to {lead} could not be sent: {e}")

    jobs = [job for unit in done for job in unit["drawingJobs"]] if drawings_ok else []
    summary = {
        "standaloneAssemblies": sum(1 for u in done if u["kind"] == "standalone"),
        "groupAssemblies": sum(1 for u in done if u["kind"] == "group"),
        "childParts": sum(u.get("childParts", 0) for u in done),
        "quantityUpdates": sum(1 for u in done if u.get("quantityUpdate")),
        "detailUpdates": sum(1 for u in done if u.get("detailsUpdate")),
        "removals": sum(1 for u in done if u.get("removal")),
        "existingAdded": sum(1 for u in done if u.get("unchanged")),
        "drawingsCreated": sum(1 for j in jobs if not j["existingRowId"]),
        "drawingsUpdated": sum(1 for j in jobs if j["existingRowId"]),
        "processRows": process_rows,
        "emailSent": email_sent,
        "projectLeadEmails": lead_emails_sent,
        "warnings": warnings,
    }
    if failure:
        return _error(502, failure, submitted=len(done), **summary)
    return summary
