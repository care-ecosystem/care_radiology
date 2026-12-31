from enum import Enum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from care_radiology.constants import VALIDATE_MAX_SOP_INSTANCES, VALIDATE_MAX_STUDIES

DicomUID = Annotated[str, Field(pattern=r"^[0-9.]+$", max_length=64)]


class StudyValidateSpec(BaseModel):
    study_uid: DicomUID
    accession_number: str | None = None
    sop_instance_uids: list[DicomUID] = Field(min_length=1)


class ImagingStudyValidateSpec(BaseModel):
    encounter_id: UUID
    service_request_id: UUID | None = None
    studies: list[StudyValidateSpec] = Field(min_length=1, max_length=VALIDATE_MAX_STUDIES)

    @model_validator(mode="after")
    def validate_studies(self):
        if len({study.study_uid for study in self.studies}) != len(self.studies):
            raise ValueError("Each study_uid must appear only once")
        if sum(len(study.sop_instance_uids) for study in self.studies) > VALIDATE_MAX_SOP_INSTANCES:
            raise ValueError(f"At most {VALIDATE_MAX_SOP_INSTANCES} SOP Instance UIDs are allowed")
        return self


class StudyValidateErrorSpec(BaseModel):
    study_uid: str
    type: str
    msg: str


class ImagingStudyValidateResponseSpec(BaseModel):
    valid: bool
    errors: list[StudyValidateErrorSpec]
    duplicates: list[str]


class ImagingStudyUploadSpec(BaseModel):
    """The fields of a batch upload; its `files` are checked apart from them."""

    encounter_id: UUID
    service_request_id: UUID | None = None
    study_uid: DicomUID


class ExternalImagingStudyUploadSpec(BaseModel):
    accession_number: str = Field(min_length=1, max_length=100)
    study_uid: DicomUID


class FileUploadStatus(str, Enum):
    stored = "stored"
    invalid = "invalid"


class FileUploadErrorSpec(BaseModel):
    type: str
    msg: str
    retryable: bool
    uploaded: bool


class FileUploadResultSpec(BaseModel):
    index: int
    sop_instance_uid: str | None
    status: FileUploadStatus
    error: FileUploadErrorSpec | None


class ImagingStudyUploadResponseSpec(BaseModel):
    study_uid: str
    service_request_id: UUID | None
    results: list[FileUploadResultSpec]
