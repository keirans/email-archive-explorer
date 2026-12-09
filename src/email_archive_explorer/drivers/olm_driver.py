"""Outlook for Mac OLM driver.

OLM exports are ZIP containers with one XML file per message under
``*/com.microsoft.__Messages/<folder>/message_XXXXX.xml`` and attachment
payloads beside those messages in ``com.microsoft.__Attachments`` folders.
"""

from __future__ import annotations

import html
import mimetypes
import re
import threading
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path, PurePosixPath
from typing import Optional
from xml.etree import ElementTree as ET

from email_archive_explorer.config import format_size
from email_archive_explorer.drivers.base import BaseArchiveDriver
from email_archive_explorer.drivers.rfc822 import html_to_text, message_to_detail
from email_archive_explorer.models import AttachmentSummary, MessageDetail, Recipient
from email_archive_explorer.threads import conversation_key, parse_msgid, parse_msgid_list

_MESSAGE_RE = re.compile(r"(?:^|/)com\.microsoft\.__Messages/(.+/)?message_(\d+)\.xml$", re.IGNORECASE)
_ATTACH_DIR = "/com.microsoft.__Attachments/"


@dataclass(frozen=True)
class _OlmMessage:
    zip_name: str
    folder_path: str
    index: int
    stem: str


@dataclass(frozen=True)
class _OlmAttachment:
    zip_name: str
    filename: str
    size: int
    mime_type: str


class OlmDriver(BaseArchiveDriver):
    """Read-only driver for Outlook for Mac ``.olm`` archives."""

    format_type = "olm"
    index_version = "1"

    @classmethod
    def format_name(cls) -> str:
        return "Outlook for Mac OLM"

    @classmethod
    def supported_extensions(cls) -> list[str]:
        return [".olm"]

    @classmethod
    def probe(cls, file_path: Path) -> bool:
        try:
            if not Path(file_path).is_file() or file_path.suffix.lower() != ".olm":
                return False
            if not zipfile.is_zipfile(file_path):
                return False
            with zipfile.ZipFile(file_path) as zf:
                names = zf.namelist()[:500]
                return any(n == "Categories.xml" for n in names) and any("com.microsoft.__Messages/" in n for n in names)
        except (OSError, zipfile.BadZipFile):
            return False

    def __init__(self, file_path: str | Path):
        super().__init__(file_path)
        self._zip: Optional[zipfile.ZipFile] = None
        self._lock = threading.RLock()
        self._folders: list[str] = []
        self._messages: dict[str, list[_OlmMessage]] = {}
        self._attachments: dict[str, list[_OlmAttachment]] = {}

    def open(self) -> None:
        with self._lock:
            if self._zip is not None:
                return
            self._zip = zipfile.ZipFile(self.file_path)
            self._build_index()
            self.is_open = True

    def close(self) -> None:
        with self._lock:
            if self._zip is not None:
                self._zip.close()
            self._zip = None
            self._folders = []
            self._messages = {}
            self._attachments = {}
            self.is_open = False

    def _ensure_open(self) -> zipfile.ZipFile:
        if self._zip is None:
            self.open()
        return self._zip

    def _build_index(self) -> None:
        zf = self._ensure_open()
        by_folder: dict[str, list[_OlmMessage]] = defaultdict(list)
        atts: dict[str, list[_OlmAttachment]] = defaultdict(list)
        infos = {i.filename: i for i in zf.infolist()}

        for name, info in infos.items():
            if info.is_dir():
                continue
            match = _MESSAGE_RE.search(name)
            if match:
                folder = self._folder_from_message_name(name)
                stem = PurePosixPath(name).stem.replace("message_", "")
                by_folder[folder].append(_OlmMessage(name, folder, int(match.group(2)), stem))
            elif _ATTACH_DIR in name:
                msg_dir = name.split(_ATTACH_DIR, 1)[0]
                raw = PurePosixPath(name).name
                base, _, suffix = raw.rpartition("_")
                key = f"{msg_dir}/message_{base}.xml" if base else msg_dir
                filename = raw if not suffix.isdigit() else base
                mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                atts[key].append(_OlmAttachment(name, filename or raw, info.file_size, mime))

        self._folders = sorted(by_folder)
        self._messages = {f: sorted(v, key=lambda m: (m.index, m.zip_name)) for f, v in by_folder.items()}
        self._attachments = {k: sorted(v, key=lambda a: a.zip_name) for k, v in atts.items()}

    @staticmethod
    def _folder_from_message_name(name: str) -> str:
        before = name.rsplit("/message_", 1)[0]
        account, folder = before.split("/com.microsoft.__Messages/", 1)
        account = account.strip("/") or "Local"
        folder = folder.strip("/") or "Messages"
        if account.startswith("Accounts/"):
            account = account[len("Accounts/"):]
        return f"{account}/{folder}"

    def get_folder_paths(self) -> list[str]:
        with self._lock:
            self._ensure_open()
            return list(self._folders)

    def get_folder_message_count(self, folder_path: str) -> int:
        with self._lock:
            self._ensure_open()
            if folder_path not in self._messages:
                raise KeyError(f"Folder path not found in OLM: {folder_path}")
            return len(self._messages[folder_path])

    def _message_ref(self, folder_path: str, message_index: int) -> _OlmMessage:
        self._ensure_open()
        msgs = self._messages.get(folder_path)
        if msgs is None:
            raise KeyError(f"Folder path not found in OLM: {folder_path}")
        if message_index < 0 or message_index >= len(msgs):
            raise IndexError(f"Message index {message_index} out of range (folder has {len(msgs)} messages)")
        return msgs[message_index]

    def _read_email_xml(self, ref: _OlmMessage) -> ET.Element:
        zf = self._ensure_open()
        root = ET.fromstring(zf.read(ref.zip_name))
        email = root.find("email")
        return email if email is not None else root

    @staticmethod
    def _text(el: ET.Element, name: str) -> str:
        found = el.find(name)
        return "" if found is None or found.text is None else found.text.strip()

    @staticmethod
    def _addresses(el: ET.Element, container: str, rtype: str) -> list[Recipient]:
        out: list[Recipient] = []
        parent = el.find(container)
        if parent is None:
            return out
        for addr in parent.findall("emailAddress"):
            out.append(Recipient(
                name=addr.attrib.get("OPFContactEmailAddressName", ""),
                email=addr.attrib.get("OPFContactEmailAddressAddress", ""),
                recipient_type=rtype,
            ))
        return out

    @staticmethod
    def _date_iso(value: str) -> Optional[str]:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None).isoformat()
        except ValueError:
            return value

    def _attachment_summaries(self, ref: _OlmMessage, msg_id: int) -> list[AttachmentSummary]:
        out = []
        for i, att in enumerate(self._attachments.get(ref.zip_name, [])):
            out.append(AttachmentSummary(
                id=i + 1,
                message_id=msg_id,
                attachment_index=i,
                filename=att.filename,
                size_bytes=att.size,
                size_formatted=format_size(att.size),
                mime_type=att.mime_type,
                download_url=f"/api/messages/{msg_id}/attachments/{i + 1}?download=1",
                view_url=f"/api/messages/{msg_id}/attachments/{i + 1}",
            ))
        return out

    def get_message_detail(self, folder_path: str, message_index: int, msg_id: int = 0) -> MessageDetail:
        return self._build_detail(folder_path, message_index, msg_id, True)

    def get_message_for_index(self, folder_path: str, message_index: int) -> MessageDetail:
        return self._build_detail(folder_path, message_index, 0, False)

    def _build_detail(self, folder_path: str, message_index: int, msg_id: int, full: bool) -> MessageDetail:
        with self._lock:
            ref = self._message_ref(folder_path, message_index)
            el = self._read_email_xml(ref)
            subject = self._text(el, "OPFMessageCopySubject") or "(No Subject)"
            html_body = self._text(el, "OPFMessageCopyHTMLBody")
            body_plain = self._text(el, "OPFMessageCopyBody") or self._text(el, "OPFMessageCopyPreview")
            if not body_plain and html_body:
                body_plain = html_to_text(html_body)
            recipients = []
            recipients += self._addresses(el, "OPFMessageCopyToAddresses", "To")
            recipients += self._addresses(el, "OPFMessageCopyCCAddresses", "Cc")
            recipients += self._addresses(el, "OPFMessageCopyBCCAddresses", "Bcc")
            senders = self._addresses(el, "OPFMessageCopyFromAddresses", "From")
            sender = senders[0] if senders else Recipient()
            attachments = self._attachment_summaries(ref, msg_id)
            msgid = parse_msgid(self._text(el, "OPFMessageCopyMessageID"))
            in_reply_to = parse_msgid(self._text(el, "OPFMessageCopyInReplyTo"))
            refs = parse_msgid_list(self._text(el, "OPFMessageCopyReferences"))
            try:
                conv = conversation_key(self._text(el, "OPFMessageCopyThreadIndex"))
            except Exception:
                conv = None
            return MessageDetail(
                id=msg_id,
                folder_id=0,
                folder_path=folder_path,
                message_index=message_index,
                identifier=abs(hash(ref.zip_name)) & 0xFFFFFFFF,
                subject=subject,
                sender_name=sender.name or sender.email,
                sender_email=sender.email,
                date_iso=self._date_iso(self._text(el, "OPFMessageCopyReceivedTime") or self._text(el, "OPFMessageCopySentTime")),
                has_attachments=bool(attachments),
                attachment_count=len(attachments),
                recipients=recipients,
                body_plain=body_plain,
                body_html=html_body if full else None,
                attachments=attachments,
                transport_headers=self._headers(el) if full else None,
                message_id_hdr=msgid,
                in_reply_to=in_reply_to,
                references=refs,
                conversation_key=conv,
                conversation_topic=self._text(el, "OPFMessageCopyThreadTopic") or None,
            )

    def _headers(self, el: ET.Element) -> str:
        pairs = []
        subj = self._text(el, "OPFMessageCopySubject")
        if subj:
            pairs.append(("Subject", subj))
        for label, container in (("From", "OPFMessageCopyFromAddresses"), ("To", "OPFMessageCopyToAddresses"), ("Cc", "OPFMessageCopyCCAddresses")):
            vals = [f'{a.name} <{a.email}>' if a.name and a.email else (a.email or a.name) for a in self._addresses(el, container, label)]
            if vals:
                pairs.append((label, ", ".join(vals)))
        date = self._text(el, "OPFMessageCopyReceivedTime") or self._text(el, "OPFMessageCopySentTime")
        if date:
            pairs.append(("Date", date))
        msgid = self._text(el, "OPFMessageCopyMessageID")
        if msgid:
            pairs.append(("Message-ID", msgid if msgid.startswith("<") else f"<{msgid}>"))
        return "\n".join(f"{k}: {v}" for k, v in pairs) or None

    def get_attachment_bytes(self, folder_path: str, message_index: int, attachment_index: int) -> tuple[str, bytes]:
        with self._lock:
            ref = self._message_ref(folder_path, message_index)
            atts = self._attachments.get(ref.zip_name, [])
            if attachment_index < 0 or attachment_index >= len(atts):
                raise IndexError(f"Attachment index {attachment_index} out of range ({len(atts)})")
            att = atts[attachment_index]
            return att.filename, self._ensure_open().read(att.zip_name)

    def get_raw_message(self, folder_path: str, message_index: int) -> Optional[bytes]:
        with self._lock:
            ref = self._message_ref(folder_path, message_index)
            el = self._read_email_xml(ref)
            msg = EmailMessage()
            msg["Subject"] = self._text(el, "OPFMessageCopySubject") or "(No Subject)"
            sender = (self._addresses(el, "OPFMessageCopyFromAddresses", "From") or [Recipient()])[0]
            if sender.email or sender.name:
                msg["From"] = f'{sender.name} <{sender.email}>' if sender.name and sender.email else (sender.email or sender.name)
            tos = self._addresses(el, "OPFMessageCopyToAddresses", "To")
            if tos:
                msg["To"] = ", ".join(f'{r.name} <{r.email}>' if r.name and r.email else (r.email or r.name) for r in tos)
            msgid = self._text(el, "OPFMessageCopyMessageID")
            msg["Message-ID"] = msgid if msgid.startswith("<") else f"<{msgid or make_msgid()}>"
            date = self._text(el, "OPFMessageCopyReceivedTime") or self._text(el, "OPFMessageCopySentTime")
            if date:
                try:
                    msg["Date"] = format_datetime(datetime.fromisoformat(date.replace("Z", "+00:00")))
                except ValueError:
                    msg["Date"] = date
            body = self._text(el, "OPFMessageCopyBody") or self._text(el, "OPFMessageCopyPreview") or ""
            msg.set_content(body)
            html_body = self._text(el, "OPFMessageCopyHTMLBody")
            if html_body:
                msg.add_alternative(html_body, subtype="html")
            for att in self._attachments.get(ref.zip_name, []):
                data = self._ensure_open().read(att.zip_name)
                maintype, _, subtype = att.mime_type.partition("/")
                msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=att.filename)
            return msg.as_bytes()

    def technical_details(self) -> list[dict]:
        with self._lock:
            zf = self._ensure_open()
            return [{"title": "OLM package", "items": [
                {"label": "Container", "value": "ZIP"},
                {"label": "Entries", "value": f"{len(zf.infolist()):,}"},
                {"label": "Mail folders", "value": f"{len(self._folders):,}"},
                {"label": "Messages", "value": f"{sum(len(v) for v in self._messages.values()):,}"},
                {"label": "Access", "value": "Opened read-only; XML messages parsed in place"},
            ]}]

    def describe(self) -> str:
        return "Outlook for Mac OLM (ZIP/XML)"
