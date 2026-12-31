import io
import logging
import uuid
import zlib
from datetime import datetime
from enum import Enum
from urllib.parse import quote

import requests
from django.utils import timezone

from care_radiology.constants import DCM4CHEE_BASEURL
from care_radiology.settings import plugin_settings

logger = logging.getLogger(__name__)


def get_pacs_query_timeout():
    """Returns (connect_timeout, read_timeout) tuple for QIDO-RS queries"""
    return (
        plugin_settings.CARE_RADIOLOGY_PACS_CONNECT_TIMEOUT,
        plugin_settings.CARE_RADIOLOGY_PACS_QUERY_TIMEOUT,
    )


class DICOM_TAG(Enum):
    StudyModalities = "00080061"
    StudyDescription = "00081030"
    StudyDate = "00080020"
    StudyTime = "00080030"
    TimezoneOffsetFromUTC = "00080201"

    SeriesInstanceUID = "0020000E"
    SeriesModality = "00080060"
    SeriesNumber = "00200011"
    NumberOfSeriesRelatedInstances = "00201209"
    SeriesDescription = "0008103E"

    SOPInstanceUID = "00080018"

    NumberOfStudyRelatedSeries = "00201206"
    NumberOfStudyRelatedInstances = "00201208"

    ReferencedSOPSequence = "00081199"
    FailedSOPSequence = "00081198"
    ReferencedSOPInstanceUID = "00081155"
    FailureReason = "00081197"


def _query_pacs(url, log_ctx, params=None):
    """GET a PACS endpoint and return parsed JSON, or None (logged) on timeout/failure."""
    try:
        response = requests.get(
            url=url,
            headers={"Accept": "application/json"},
            params=params,
            timeout=get_pacs_query_timeout(),
        )
    except requests.Timeout:
        logger.warning("PACS query timeout for %s", log_ctx)
        return None

    if not response.ok:
        logger.warning("PACS query failed for %s: status=%s", log_ctx, response.status_code)
        return None

    try:
        return response.json()
    except ValueError:
        logger.warning("PACS returned invalid JSON for %s", log_ctx)
        return None


_SOP_INSTANCE_QUERY_PAGE_SIZE = 1000


def d_query_study_sop_instance_uids(study_uid):
    """
    The SOP Instance UIDs of every instance the PACS has for the study, fetched a page at a
    time, or None (logged) if the PACS could not be queried.
    """
    url = f"{DCM4CHEE_BASEURL}/rs/studies/{quote(study_uid, safe='')}/instances"
    sop_instance_uids = []
    offset = 0
    while True:
        try:
            response = requests.get(
                url=url,
                headers={"Accept": "application/dicom+json"},
                params={
                    "includefield": DICOM_TAG.SOPInstanceUID.value,
                    "limit": _SOP_INSTANCE_QUERY_PAGE_SIZE,
                    "offset": offset,
                },
                timeout=get_pacs_query_timeout(),
            )
        except requests.RequestException as e:
            logger.warning("PACS query failed for study %s instances: %s", study_uid, e)
            return None
        # QIDO-RS answers a query with no matches with 204 and no body.
        if response.status_code == 204:
            return sop_instance_uids
        if not response.ok:
            logger.warning("PACS query failed for study %s instances: status=%s", study_uid, response.status_code)
            return None
        try:
            page = response.json()
        except ValueError:
            logger.warning("PACS returned invalid JSON for study %s instances", study_uid)
            return None
        for instance in page:
            sop_instance_uids.extend(d_find(instance, DICOM_TAG.SOPInstanceUID.value)[:1])
        if len(page) < _SOP_INSTANCE_QUERY_PAGE_SIZE:
            return sop_instance_uids
        offset += len(page)


_STUDY_COUNT_QUERY_TIMEOUT = 5


def d_query_study_counts(study_uid):
    """The study's series and instance counts in the PACS, or None (logged) if they could not be read."""
    try:
        response = requests.get(
            f"{DCM4CHEE_BASEURL}/rs/studies",
            headers={"Accept": "application/dicom+json"},
            params={
                "StudyInstanceUID": study_uid,
                "includefield": ",".join(
                    [DICOM_TAG.NumberOfStudyRelatedSeries.value, DICOM_TAG.NumberOfStudyRelatedInstances.value]
                ),
            },
            timeout=_STUDY_COUNT_QUERY_TIMEOUT,
        )
        response.raise_for_status()
        study = response.json()[0]
        return (
            int(d_find(study, DICOM_TAG.NumberOfStudyRelatedSeries.value)[0]),
            int(d_find(study, DICOM_TAG.NumberOfStudyRelatedInstances.value)[0]),
        )
    except (requests.RequestException, ValueError, TypeError, LookupError) as e:
        logger.warning("Could not read the counts of study %s from the PACS: %s", study_uid, e)
        return None


def d_query_series_for_study(study_id):
    data = _query_pacs(f"{DCM4CHEE_BASEURL}/rs/studies/{study_id}/series", f"study {study_id} series")
    return data or None


def d_query_study(study_uid):
    data = _query_pacs(
        f"{DCM4CHEE_BASEURL}/rs/studies",
        f"study {study_uid}",
        params={
            "StudyInstanceUID": study_uid,
            "includefield": ",".join(
                [
                    DICOM_TAG.StudyDescription.value,
                    DICOM_TAG.StudyModalities.value,
                    DICOM_TAG.StudyDate.value,
                    DICOM_TAG.StudyTime.value,
                    DICOM_TAG.TimezoneOffsetFromUTC.value,
                ]
            ),
        },
    )
    if isinstance(data, list) and data:
        return data[0]

    return None


def d_find(data: any, key):
    results = []
    if isinstance(data, dict):
        if key in data:
            results.extend(data[key].get("Value", []))
        for v in data.values():
            results.extend(d_find(v, key))
    elif isinstance(data, list):
        for item in data:
            results.extend(d_find(item, key))

    return results


def d_datetime_to_iso(da, tm=None, tz_offset=None):
    if not da:
        return None

    year = int(da[0:4])
    month = int(da[4:6])
    day = int(da[6:8])

    if tm:
        # TM is HH[MM[SS[.FFFFFF]]]; older files may use HH:MM:SS.
        hhmmss, _, fraction = tm.strip().replace(":", "").partition(".")
        hours = int(hhmmss[0:2])
        minutes = int(hhmmss[2:4] or 0)
        seconds = int(hhmmss[4:6] or 0)
        microseconds = int((fraction + "000000")[:6])

        dt = datetime(year, month, day, hours, minutes, seconds, microseconds)
    else:
        dt = datetime(year, month, day)

    # TimezoneOffsetFromUTC (0008,0201), e.g. "+0530". Without it, or if it is
    # malformed, the study is assumed to be in the server's timezone.
    if tz_offset:
        try:
            return dt.replace(tzinfo=datetime.strptime(tz_offset.strip(), "%z").tzinfo).isoformat()
        except ValueError:
            pass

    return timezone.make_aware(dt).isoformat()


def parse_date(date_str):
    if not date_str:
        return None
    for date_format in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str, date_format)
        except ValueError:
            pass
    raise ValueError("Must be a date (YYYY-MM-DD) or a date and time (YYYY-MM-DD HH:MM:SS)")


class MultipartRelatedBody:
    """
    DICOM files as one multipart/related request body, read from the files as it is sent instead of being held in
    memory. Its length is known upfront, so it is sent with a Content-Length.
    """

    def __init__(self, files):
        boundary = f"DICOMBOUNDARY-{uuid.uuid4().hex}"
        self.content_type = f'multipart/related; type="application/dicom"; boundary={boundary}'
        self._parts = []
        self._length = 0
        for file_obj in files:
            size = file_obj.seek(0, io.SEEK_END)
            file_obj.seek(0)
            header = f"--{boundary}\r\nContent-Type: application/dicom\r\nContent-Length: {size}\r\n\r\n".encode()
            self._parts += [io.BytesIO(header), file_obj, io.BytesIO(b"\r\n")]
            self._length += len(header) + size + 2
        closing = f"--{boundary}--\r\n".encode()
        self._parts.append(io.BytesIO(closing))
        self._length += len(closing)

    def __len__(self):
        return self._length

    def __iter__(self):
        while chunk := self.read(_INFLATE_CHUNK_SIZE):
            yield chunk

    def read(self, size=-1):
        if size is None or size < 0:
            size = self._length
        chunks = []
        while size and self._parts:
            chunk = self._parts[0].read(size)
            if chunk:
                chunks.append(chunk)
                size -= len(chunk)
            else:
                self._parts.pop(0)
        return b"".join(chunks)


def read_stow_results(response):
    """
    The SOP Instance UIDs a STOW-RS response lists as stored, and the failure reason (None when it has none) of each
    one it lists as failed.
    """
    try:
        dataset = response.json()
    except ValueError:
        logger.warning("PACS returned invalid JSON for an upload: status=%s", response.status_code)
        return set(), {}
    if isinstance(dataset, list):
        dataset = dataset[0] if dataset else {}

    def items(tag):
        return dataset.get(tag.value, {}).get("Value", [])

    def first(item, tag):
        return (item.get(tag.value, {}).get("Value") or [None])[0]

    stored = {first(item, DICOM_TAG.ReferencedSOPInstanceUID) for item in items(DICOM_TAG.ReferencedSOPSequence)}
    failed = {
        first(item, DICOM_TAG.ReferencedSOPInstanceUID): first(item, DICOM_TAG.FailureReason)
        for item in items(DICOM_TAG.FailedSOPSequence)
    }
    return stored, failed


FILE_META_GROUP = 0x0002
# Every VR that uses the 12-byte (VR, reserved, 4-byte length) header in explicit VR.
_EXPLICIT_VR_LONG_FORM_VRS = (b"OB", b"OD", b"OF", b"OL", b"OV", b"OW", b"SQ", b"SV", b"UC", b"UN", b"UR", b"UT", b"UV")

TRANSFER_SYNTAX_UID = (0x0002, 0x0010)
SOP_INSTANCE_UID = (0x0008, 0x0018)
ACCESSION_NUMBER = (0x0008, 0x0050)
STUDY_INSTANCE_UID = (0x0020, 0x000D)

ITEM = (0xFFFE, 0xE000)
ITEM_DELIMITATION = (0xFFFE, 0xE00D)
SEQUENCE_DELIMITATION = (0xFFFE, 0xE0DD)

IMPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2"
EXPLICIT_VR_BIG_ENDIAN = "1.2.840.10008.1.2.2"
DEFLATED_EXPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2.1.99"

UNDEFINED_LENGTH = 0xFFFFFFFF

_INFLATE_CHUNK_SIZE = 64 * 1024

_MAX_VALUE_LENGTH = 1024

_MAX_SEQUENCE_DEPTH = 16


class DicomParseError(Exception):
    """The file could not be parsed far enough to tell whether it holds a value."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class _InflatingReader:
    """
    Read-only stream over a raw-deflated dataset that inflates only as much as is read.

    The parser stops at the first tag past the one it reads, so this avoids
    decompressing the whole file without imposing a fixed cut-off that would make
    a valid dataset look truncated.
    """

    def __init__(self, raw):
        self._raw = raw
        self._inflater = zlib.decompressobj(-zlib.MAX_WBITS)
        self._buffer = bytearray()

    def read(self, length):
        while len(self._buffer) < length and not self._inflater.eof:
            # Feed back what the previous call left unconsumed before reading more
            # input, and cap each call's output so a small input cannot expand
            # unboundedly in a single step.
            data = self._inflater.unconsumed_tail or self._raw.read(_INFLATE_CHUNK_SIZE)
            if not data:
                break
            self._buffer += self._inflater.decompress(data, _INFLATE_CHUNK_SIZE)
        chunk = bytes(self._buffer[:length])
        del self._buffer[:length]
        return chunk


def _read_exact(stream, length):
    data = stream.read(length)
    if len(data) < length:
        raise DicomParseError("File ends in the middle of a data element")
    return data


def _read_element_header(stream, implicit_vr, byteorder):
    """
    Read one data element's header, returning (tag, VR, value length), or None at a clean
    end of data. The VR is None in implicit VR and for items and delimiters, which have
    none in either encoding. The value is left unread so the caller can decide from the
    tag whether it is worth reading at all.
    """
    header = stream.read(4)
    if not header:
        return None
    if len(header) < 4:
        raise DicomParseError("File ends in the middle of a data element")
    tag = (int.from_bytes(header[0:2], byteorder), int.from_bytes(header[2:4], byteorder))

    vr = None
    if implicit_vr or tag[0] == ITEM[0]:
        length = int.from_bytes(_read_exact(stream, 4), byteorder)
    else:
        vr = _read_exact(stream, 2)
        if vr in _EXPLICIT_VR_LONG_FORM_VRS:
            _read_exact(stream, 2)
            length = int.from_bytes(_read_exact(stream, 4), byteorder)
        else:
            length = int.from_bytes(_read_exact(stream, 2), byteorder)
    return tag, vr, length


def _check_defined_length(tag, length):
    if length == UNDEFINED_LENGTH:
        raise DicomParseError(f"Undefined-length element ({tag[0]:04X},{tag[1]:04X}) is not supported here")


def _read_value(stream, tag, length):
    """Read a value the parser needs, refusing lengths no valid value of that tag has."""
    _check_defined_length(tag, length)
    if length > _MAX_VALUE_LENGTH:
        raise DicomParseError(f"Element ({tag[0]:04X},{tag[1]:04X}) declares an implausible length of {length} bytes")
    return _read_exact(stream, length)


def _skip_value(stream, tag, length):
    """Move past a value without holding it in memory."""
    _check_defined_length(tag, length)
    if hasattr(stream, "seek"):
        # Seeking past the end would not fail, so check the declared length fits.
        position = stream.tell()
        end = stream.seek(0, io.SEEK_END)
        if position + length > end:
            raise DicomParseError("File ends in the middle of a data element")
        stream.seek(position + length)
        return
    while length:
        length -= len(_read_exact(stream, min(length, _INFLATE_CHUNK_SIZE)))


def _skip_element(stream, tag, vr, length, implicit_vr, byteorder, depth=0):
    """
    Move past an element's value. An undefined length before the Pixel Data can only be a
    sequence, whose items are walked to its delimiter; one with VR UN is encoded in implicit
    VR little endian, whatever the transfer syntax.
    """
    if length != UNDEFINED_LENGTH:
        _skip_value(stream, tag, length)
        return
    if depth >= _MAX_SEQUENCE_DEPTH:
        raise DicomParseError("Sequences are nested too deeply")
    if vr == b"UN":
        implicit_vr, byteorder = True, "little"
    while True:
        header = _read_element_header(stream, implicit_vr, byteorder)
        if header is None:
            raise DicomParseError("File ends in the middle of a sequence")
        item_tag, _, item_length = header
        if item_tag == SEQUENCE_DELIMITATION:
            return
        if item_tag != ITEM:
            raise DicomParseError(f"Unexpected element ({item_tag[0]:04X},{item_tag[1]:04X}) in a sequence")
        if item_length != UNDEFINED_LENGTH:
            _skip_value(stream, item_tag, item_length)
            continue
        while True:
            header = _read_element_header(stream, implicit_vr, byteorder)
            if header is None:
                raise DicomParseError("File ends in the middle of a sequence item")
            if header[0] == ITEM_DELIMITATION:
                break
            _skip_element(stream, *header, implicit_vr, byteorder, depth + 1)


def _read_dataset_strings(file_obj, target_tags, name):
    """
    Read string elements of the dataset (not the file meta group) from a DICOM Part 10 file in one pass, keyed by
    tag. One that is missing or empty is None; raises DicomParseError if the file cannot be parsed far enough to
    determine every value.
    """
    values = dict.fromkeys(target_tags)
    last_tag = max(target_tags)
    try:
        file_obj.seek(0)
        if file_obj.read(132)[128:] != b"DICM":
            raise DicomParseError("Not a DICOM Part 10 file (missing DICM preamble)")

        transfer_syntax = None
        while True:
            dataset_start = file_obj.tell()
            group = file_obj.read(2)
            if len(group) < 2:
                raise DicomParseError("File contains no dataset after the file meta group")
            file_obj.seek(dataset_start)
            if int.from_bytes(group, "little") != FILE_META_GROUP:
                break
            tag, _, length = _read_element_header(file_obj, implicit_vr=False, byteorder="little")
            if tag == TRANSFER_SYNTAX_UID:
                value = _read_value(file_obj, tag, length)
                transfer_syntax = value.decode("ascii").rstrip("\x00").strip()
            else:
                _skip_value(file_obj, tag, length)

        stream = file_obj
        if transfer_syntax == DEFLATED_EXPLICIT_VR_LITTLE_ENDIAN:
            stream = _InflatingReader(file_obj)

        implicit_vr = transfer_syntax == IMPLICIT_VR_LITTLE_ENDIAN
        byteorder = "big" if transfer_syntax == EXPLICIT_VR_BIG_ENDIAN else "little"

        while True:
            header = _read_element_header(stream, implicit_vr, byteorder)
            if header is None:
                return values
            tag, vr, length = header
            # Elements are in ascending tag order, so once past the last target tag
            # the rest are known to be absent, whatever this element's value holds.
            if tag > last_tag:
                return values
            if tag not in values:
                _skip_element(stream, tag, vr, length, implicit_vr, byteorder)
                continue
            value = _read_value(stream, tag, length)
            # Values are padded to an even length with a trailing space (or null for UIDs).
            values[tag] = value.decode("ascii", errors="replace").rstrip("\x00").strip() or None
            if tag == last_tag:
                return values
    except DicomParseError as e:
        logger.warning("Could not read %s from DICOM file: %s", name, e.message)
        raise
    except (OSError, UnicodeDecodeError, ValueError, zlib.error) as e:
        logger.warning("Could not read %s from DICOM file: %s", name, e)
        raise DicomParseError(f"Could not parse DICOM file: {e}") from e
    finally:
        # The upload to the PACS reads the file from the start.
        file_obj.seek(0)


def read_upload_identifiers(file_obj):
    """
    Read the Study Instance UID, SOP Instance UID and Accession Number from a DICOM Part 10 file. The SOP Instance
    UID is the dataset's, which is the one the PACS stores the file under and names in its STOW-RS response.
    """
    values = _read_dataset_strings(
        file_obj, [SOP_INSTANCE_UID, ACCESSION_NUMBER, STUDY_INSTANCE_UID], "the upload's identifiers"
    )
    return values[STUDY_INSTANCE_UID], values[SOP_INSTANCE_UID], values[ACCESSION_NUMBER]
