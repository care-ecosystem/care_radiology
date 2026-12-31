import gzip
import logging
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass
from typing import Any

import requests
from django.core.cache import cache
from django.db import transaction
from django.db.models.functions import Greatest

from care_radiology.constants import (
    BATCH_UPLOAD_MAX_UNZIPPED_SIZE,
    DCM4CHEE_BASEURL,
    DICOM_SOP_INSTANCE_BATCH_CLAIM,
    DICOM_SOP_INSTANCE_CLEANUP_POLL_INTERVAL,
    DICOM_SOP_INSTANCE_CLEANUP_WAIT,
    DICOM_SOP_INSTANCE_KEY_TEMPLATE,
    DICOM_SOP_INSTANCE_UPLOAD_KEY_TEMPLATE,
    DICOM_STUDY_CACHE_KEY_TEMPLATE,
    DICOM_STUDY_SOP_GENERATION_KEY_TEMPLATE,
)
from care_radiology.models.dicom_study import DicomStudy
from care_radiology.models.imaging_study import ImagingStudy, ImagingStudyStatus
from care_radiology.services.dicom_service import (
    _SOP_INSTANCE_KEY_TIMEOUT,
    DicomUploadError,
    StudyLinkConflictError,
    _cache_study_links,
    _cached_study_links,
    _check_study_not_linked_elsewhere,
    _is_cleanup_marker,
    _link_study,
    _load_study_links,
    _lock_study_uid,
    _seed_sop_set,
    _start_failed_upload_cleanup,
    _upload_claim_timeout,
    _validation_error,
    imaging_study_for_encounter,
    imaging_study_for_service_request,
)
from care_radiology.settings import plugin_settings
from care_radiology.utils.dicom import (
    DicomParseError,
    MultipartRelatedBody,
    d_query_study_counts,
    read_stow_results,
    read_upload_identifiers,
)
from care_radiology.utils.patient import get_dicom_patient_id

logger = logging.getLogger(__name__)

_GZIP_MAGIC = b"\x1f\x8b"
_UNZIP_CHUNK_SIZE = 1024 * 1024

# Message of each error a file can have, and whether sending the same file again can succeed.
_FILE_ERRORS = {
    "file_unreadable": ("Could not read the DICOM file", False),
    "file_too_large": ("The files of the batch unzip to more than 2 GB", False),
    "study_uid_mismatch": ("The file is of another study than study_uid", False),
    "accession_number_mismatch": ("Accession number in the DICOM file does not match the service request", False),
    "duplicate_in_request": ("Another file of the batch has the same SOP Instance UID", False),
    "duplicate": ("File is already in the PACS", False),
    "pacs_rejected": ("The PACS rejected the file", False),
    "study_link_conflict": ("Study is already linked elsewhere", False),
    "study_archived": ("The study was archived during the upload", False),
    "upload_in_progress": ("Another request is uploading this file", True),
    "cleanup_in_progress": (
        "A failed upload of this file is still being removed from the PACS, try again shortly",
        True,
    ),
    "cache_unavailable": ("The file could not be reserved for the upload, try again later", True),
    "pacs_unavailable": ("Could not reach the PACS, try again later", True),
    "pacs_error": ("The PACS could not store the file", True),
    "pacs_timeout": ("The PACS did not answer in time", True),
}


class StudyArchivedError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


@dataclass
class _BatchFile:
    index: int
    # The file as sent to the PACS: the uploaded file, or the temporary file it was unzipped to.
    stream: Any
    sop_instance_uid: str | None = None
    claim_key: str | None = None
    error: dict | None = None

    def reject(self, error_type, msg=None, uploaded=False):
        default_msg, retryable = _FILE_ERRORS[error_type]
        self.error = {"type": error_type, "msg": msg or default_msg, "retryable": retryable, "uploaded": uploaded}

    def result(self):
        return {
            "index": self.index,
            "sop_instance_uid": self.sop_instance_uid,
            "status": "invalid" if self.error else "stored",
            "error": self.error,
        }


def _accepted(files):
    return [file for file in files if file.error is None]


# ---------------------------------------------------------------------------
# Checks shared by validate and upload
# ---------------------------------------------------------------------------


def find_imaging_study(encounter, service_request=None):
    """
    The imaging study of the service request, or without one the encounter's that has none. An unsaved one is
    returned when there is none yet: it is only created once a file is stored. Rejects a cancelled one.
    """
    if service_request is None:
        imaging_study = ImagingStudy.objects.filter(encounter=encounter, service_request__isnull=True).first()
    else:
        imaging_study = ImagingStudy.objects.filter(service_request=service_request).first()
    if imaging_study is None:
        # Set by id, so the service request does not cache the unsaved record as its imaging study.
        return ImagingStudy(
            service_request_id=service_request.pk if service_request else None,
            encounter_id=encounter.pk,
            patient_id=encounter.patient_id,
        )
    if imaging_study.status == ImagingStudyStatus.CANCELLED:
        raise _validation_error("imaging_study_cancelled", "The service request's imaging study is cancelled")
    return imaging_study


def _check_study_not_archived(imaging_study, study_uid, links):
    """
    Rejects a Study UID that only archived records have, whose files are still in the PACS: the PACS would ignore
    the new files and report success. The Study UID of a study deleted from the PACS is cleared, so it passes.
    """
    if links:
        return
    patient_ids = set(
        DicomStudy.objects.filter(dicom_study_uid=study_uid, is_archived=True).values_list(
            "imaging_study__patient_id", flat=True
        )
    )
    if not patient_ids:
        return
    if imaging_study.patient_id in patient_ids:
        raise StudyArchivedError("Study is archived, restore it before uploading")
    raise StudyArchivedError("Study is archived under another patient")


def _check_study(imaging_study, study_uid, links):
    _check_study_not_archived(imaging_study, study_uid, links)
    _check_study_not_linked_elsewhere(imaging_study, links)


def _find_stored_sop_instances(study_uid, sop_instance_uids):
    """Which of the SOP Instance UIDs the PACS has, from the study's cached keys, filled from the PACS if needed."""
    generation = cache.get(DICOM_STUDY_SOP_GENERATION_KEY_TEMPLATE.format(study_uid)) or _seed_sop_set(study_uid)
    uid_by_key = {
        DICOM_SOP_INSTANCE_KEY_TEMPLATE.format(study_uid, generation, sop_instance_uid): sop_instance_uid
        for sop_instance_uid in sop_instance_uids
    }
    return {uid_by_key[key] for key in cache.get_many(list(uid_by_key))}


# ---------------------------------------------------------------------------
# Validate
# ---------------------------------------------------------------------------


def validate_studies(imaging_study, studies):
    """
    Checks the studies before their files are sent, saving nothing: the upload repeats every check on the files.
    Raises DicomUploadError when the PACS cannot be asked for duplicates.
    """
    check_accession_number = (
        imaging_study.service_request_id is not None and plugin_settings.CARE_RADIOLOGY_VALIDATE_ACCESSION_NUMBER
    )
    errors = []
    duplicates = []
    for study in studies:
        if check_accession_number and (
            not study.accession_number or study.accession_number.strip() != imaging_study.accession_number
        ):
            errors.append(
                {
                    "study_uid": study.study_uid,
                    "type": "accession_number_mismatch",
                    "msg": "Accession number does not match the service request",
                }
            )
            continue
        try:
            _check_study(imaging_study, study.study_uid, _cached_study_links(study.study_uid))
        except StudyArchivedError as e:
            errors.append({"study_uid": study.study_uid, "type": "study_archived", "msg": e.message})
            continue
        except StudyLinkConflictError as e:
            errors.append({"study_uid": study.study_uid, "type": "study_link_conflict", "msg": e.message})
            continue
        if plugin_settings.CARE_RADIOLOGY_REJECT_DUPLICATE_SOP_INSTANCE:
            stored = _find_stored_sop_instances(study.study_uid, study.sop_instance_uids)
            duplicates.extend(uid for uid in dict.fromkeys(study.sop_instance_uids) if uid in stored)
    return {"valid": not errors, "errors": errors, "duplicates": duplicates}


# ---------------------------------------------------------------------------
# Upload: files
# ---------------------------------------------------------------------------


def _is_gzipped(stream):
    """A DICOM file's 128-byte preamble may hold anything, so a file with the DICM prefix is never taken as gzip."""
    stream.seek(0)
    start = stream.read(132)
    stream.seek(0)
    return start[:2] == _GZIP_MAGIC and start[128:] != b"DICM"


def _unzip(file, limit):
    """Unzips the file to a temporary file on disk, and returns its size. Rejects it when it goes over `limit`."""
    unzipped = tempfile.TemporaryFile()
    size = 0
    try:
        with gzip.GzipFile(fileobj=file.stream) as zipped:
            while chunk := zipped.read(_UNZIP_CHUNK_SIZE):
                size += len(chunk)
                if size > limit:
                    file.reject("file_too_large")
                    break
                unzipped.write(chunk)
    except (gzip.BadGzipFile, EOFError, zlib.error):
        file.reject("file_unreadable")
    except BaseException:
        unzipped.close()
        raise
    if file.error:
        unzipped.close()
        return 0
    unzipped.seek(0)
    file.stream = unzipped
    return size


def _check_files(files, study_uid, accession_number):
    """
    Unzips each file and checks its header. The accession number is checked unless `accession_number` is None; an
    empty one matches no file.
    """
    remaining = BATCH_UPLOAD_MAX_UNZIPPED_SIZE
    seen = set()
    for file in files:
        if _is_gzipped(file.stream):
            remaining -= _unzip(file, remaining)
            if file.error:
                continue
        try:
            file_study_uid, file.sop_instance_uid, file_accession_number = read_upload_identifiers(file.stream)
        except DicomParseError:
            file.reject("file_unreadable")
            continue
        if not file_study_uid or not file.sop_instance_uid:
            file.reject("file_unreadable")
        elif file_study_uid != study_uid:
            file.reject("study_uid_mismatch")
        elif accession_number is not None and (not file_accession_number or file_accession_number != accession_number):
            file.reject("accession_number_mismatch")
        elif file.sop_instance_uid in seen:
            file.reject("duplicate_in_request")
        else:
            seen.add(file.sop_instance_uid)


# ---------------------------------------------------------------------------
# Upload: claims
# ---------------------------------------------------------------------------


def _claim_files(files, study_uid, claim):
    """
    Claims each file's SOP Instance UID for this request. A file another request is uploading is rejected; one held
    by the cleanup of a failed upload is waited for, up to one deadline shared by the batch.
    """
    deadline = time.monotonic() + DICOM_SOP_INSTANCE_CLEANUP_WAIT
    pending = _accepted(files)
    while True:
        waiting = []
        for file in pending:
            claim_key = DICOM_SOP_INSTANCE_UPLOAD_KEY_TEMPLATE.format(study_uid, file.sop_instance_uid)
            if cache.add(claim_key, claim, timeout=_upload_claim_timeout()):
                file.claim_key = claim_key
                continue
            value = cache.get(claim_key)
            if value is None:
                # Released since the add, or the cache is unavailable.
                waiting.append((file, "cache_unavailable"))
            elif _is_cleanup_marker(value):
                waiting.append((file, "cleanup_in_progress"))
            else:
                file.reject("upload_in_progress")
        if not waiting:
            return
        if time.monotonic() >= deadline:
            for file, error_type in waiting:
                file.reject(error_type)
            return
        pending = [file for file, _ in waiting]
        time.sleep(DICOM_SOP_INSTANCE_CLEANUP_POLL_INTERVAL)


def _renew_claims(files, claim):
    """Resets the expiry of the claims, so they outlast the upload. A file whose claim was lost is rejected."""
    for file in _accepted(files):
        if cache.get(file.claim_key) != claim or not cache.touch(file.claim_key, _upload_claim_timeout()):
            file.claim_key = None
            file.reject("upload_in_progress")


def _release_claims(files, claim):
    """Releases the claims this request still holds; one that expired may be another request's by now."""
    for file in files:
        if file.claim_key and cache.get(file.claim_key) == claim:
            cache.delete(file.claim_key)
        file.claim_key = None


def _clean_up_files(files, study_uid, claim):
    """Hands the claims to the cleanup of files the PACS may have stored although their upload failed."""
    for file in files:
        if file.claim_key and cache.get(file.claim_key) == claim:
            _start_failed_upload_cleanup(study_uid, file.sop_instance_uid, file.claim_key)
        file.claim_key = None


def _reject_stored_files(files, study_uid, claim):
    """Claims the files and rejects those the PACS already has. Run after claiming, so none is stored in between."""
    _claim_files(files, study_uid, claim)
    claimed = _accepted(files)
    if not claimed:
        return
    try:
        stored = _find_stored_sop_instances(study_uid, [file.sop_instance_uid for file in claimed])
    except DicomUploadError as e:
        logger.warning("Could not check the files of study %s for duplicates: %s", study_uid, e.message)
        for file in claimed:
            file.reject("pacs_unavailable")
        _release_claims(claimed, claim)
        return
    duplicates = [file for file in claimed if file.sop_instance_uid in stored]
    for file in duplicates:
        file.reject("duplicate")
    _release_claims(duplicates, claim)
    _renew_claims(files, claim)


# ---------------------------------------------------------------------------
# Upload: PACS
# ---------------------------------------------------------------------------


def _is_permanent_failure(reason):
    """
    Whether the PACS will refuse the file again. Any other reason may be temporary: dcm4chee answers 0110 (processing
    failure) both for a damaged file and for a failure of its own.
    """
    if not isinstance(reason, int):
        return False
    # A9xx: data set does not match the SOP Class, Cxxx: cannot understand, 0117: invalid SOP Instance,
    # 0122: SOP Class not supported, 0124: not authorized
    return reason >> 8 == 0xA9 or reason >> 12 == 0xC or reason in (0x0117, 0x0122, 0x0124)


def _store_files(files, study_uid, patient, claim):
    """Sends the files to the PACS in one STOW-RS request, and rejects each one the PACS does not report as stored."""
    body = MultipartRelatedBody([file.stream for file in files])
    try:
        response = requests.post(
            url=f"{DCM4CHEE_BASEURL}/rs/studies",
            # dcm4chee sets each query parameter as an attribute of the stored files, overwriting their value.
            params={"PatientID": get_dicom_patient_id(patient)},
            data=body,
            headers={"Content-Type": body.content_type, "Accept": "application/dicom+json"},
            timeout=(
                plugin_settings.CARE_RADIOLOGY_PACS_CONNECT_TIMEOUT,
                plugin_settings.CARE_RADIOLOGY_PACS_UPLOAD_TIMEOUT,
            ),
        )
    except requests.RequestException as e:
        logger.warning("Upload of %d files of study %s to the PACS failed: %s", len(files), study_uid, e)
        for file in files:
            file.reject("pacs_timeout" if isinstance(e, requests.Timeout) else "pacs_error")
        _clean_up_files(files, study_uid, claim)
        return

    # 202 when only some of the files are stored, 409 when none is.
    stored, failed = set(), {}
    if response.status_code in (200, 202, 409):
        stored, failed = read_stow_results(response)
    else:
        logger.warning("PACS answered %s to an upload of study %s", response.status_code, study_uid)

    not_stored = []
    unknown = []
    for file in files:
        if file.sop_instance_uid in stored:
            continue
        if file.sop_instance_uid not in failed:
            file.reject("pacs_error")
            unknown.append(file)
            continue
        reason = failed[file.sop_instance_uid]
        code = f"{reason:04X}" if isinstance(reason, int) else "unknown"
        logger.warning("PACS did not store %s of study %s: code %s", file.sop_instance_uid, study_uid, code)
        if _is_permanent_failure(reason):
            file.reject("pacs_rejected", f"The PACS rejected the file (code {code})")
        else:
            file.reject("pacs_error", f"The PACS could not store the file (code {code})")
        not_stored.append(file)
    _release_claims(not_stored, claim)
    _clean_up_files(unknown, study_uid, claim)


# ---------------------------------------------------------------------------
# Upload: link
# ---------------------------------------------------------------------------


def _finish_stored_files(files, study_uid, claim):
    """
    Adds the stored files to the study's cached SOP Instance keys, then releases their claims. Run once the study's
    record is committed, so keys filled from the PACS after the release have the files.
    """
    try:
        cache.delete(DICOM_STUDY_CACHE_KEY_TEMPLATE.format(study_uid))
        _cache_study_links(study_uid)
        if any(file.claim_key for file in files):
            generation = cache.get(DICOM_STUDY_SOP_GENERATION_KEY_TEMPLATE.format(study_uid)) or _seed_sop_set(
                study_uid
            )
            cache.set_many(
                {
                    DICOM_SOP_INSTANCE_KEY_TEMPLATE.format(study_uid, generation, file.sop_instance_uid): True
                    for file in files
                },
                timeout=_SOP_INSTANCE_KEY_TIMEOUT,
            )
    except Exception:
        # Without its keys, the next upload of the study fills them from the PACS, which has the files.
        logger.exception("Could not refresh the upload cache of study %s", study_uid)
    finally:
        _release_claims(files, claim)


def _link_stored_files(files, imaging_study, encounter, service_request, study_uid, user):
    """
    Links the study to the imaging study, created here if there is none yet, and saves the study's counts. The links
    and archive are checked again under the Study UID lock, as both can change while the files are sent.
    """
    # Read before the lock, so a slow PACS does not hold it.
    counts = d_query_study_counts(study_uid)
    try:
        with transaction.atomic():
            if imaging_study.pk is None:
                imaging_study = (
                    imaging_study_for_service_request(service_request)
                    if service_request
                    else imaging_study_for_encounter(encounter)
                )
            _lock_study_uid(study_uid)
            links = _load_study_links(study_uid)
            _check_study_not_archived(imaging_study, study_uid, links)
            dicom_study = _link_study(imaging_study, study_uid, links, user)
            if counts:
                # Only ever raised, so a parallel batch that read them earlier cannot lower them.
                number_of_series, number_of_instances = counts
                DicomStudy.objects.filter(pk=dicom_study.pk).update(
                    number_of_series=Greatest("number_of_series", number_of_series),
                    number_of_instances=Greatest("number_of_instances", number_of_instances),
                )
    except StudyArchivedError:
        for file in files:
            file.reject("study_archived", uploaded=True)
    except StudyLinkConflictError as e:
        for file in files:
            file.reject("study_link_conflict", e.message, uploaded=True)


def upload_dicom_batch(
    imaging_study, uploads, study_uid, encounter, service_request=None, accession_number=None, user=None
):
    """
    Stores several files of one study in the PACS with one request, and links the study to the imaging study, which
    may be an unsaved one from find_imaging_study. Returns a result per file: an invalid file does not fail the others.
    Each file's accession number must be `accession_number`, unless that is None.

    A study already linked elsewhere or archived is rejected as a whole, before anything is stored.
    """
    try:
        _check_study(imaging_study, study_uid, _cached_study_links(study_uid))
    except StudyArchivedError as e:
        raise _validation_error("study_archived", e.message, study_uid=study_uid) from e
    except StudyLinkConflictError as e:
        raise _validation_error("study_link_conflict", e.message, study_uid=study_uid) from e

    files = [_BatchFile(index=index, stream=upload) for index, upload in enumerate(uploads)]
    claim = DICOM_SOP_INSTANCE_BATCH_CLAIM.format(uuid.uuid4().hex)
    sending = False
    finished = False
    try:
        _check_files(files, study_uid, accession_number)
        if plugin_settings.CARE_RADIOLOGY_REJECT_DUPLICATE_SOP_INSTANCE:
            _reject_stored_files(files, study_uid, claim)
        else:
            logger.warning("DICOM duplicate check is disabled on this instance, uploading without it")

        if accepted := _accepted(files):
            sending = True
            _store_files(accepted, study_uid, imaging_study.patient, claim)
            sending = False
        if stored := _accepted(files):
            _link_stored_files(stored, imaging_study, encounter, service_request, study_uid, user)
            transaction.on_commit(lambda: _finish_stored_files(stored, study_uid, claim))
        finished = True
    except Exception as e:
        logger.exception("Unexpected error during the batch upload of study %s", study_uid)
        raise DicomUploadError("Exception occurred", status_code=500) from e
    finally:
        if not finished:
            # The PACS may have stored files whose request was interrupted.
            if sending:
                _clean_up_files(files, study_uid, claim)
            else:
                _release_claims(files, claim)
        for file, upload in zip(files, uploads, strict=True):
            if file.stream is not upload:
                file.stream.close()

    return [file.result() for file in files]
