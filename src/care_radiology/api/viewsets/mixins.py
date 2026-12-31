from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from care_radiology.constants import BATCH_UPLOAD_MAX_FILES, BATCH_UPLOAD_MAX_TOTAL_SIZE
from care_radiology.services.batch_upload_service import upload_dicom_batch
from care_radiology.services.dicom_service import DicomUploadError


class DicomUploadMixin:
    @staticmethod
    def get_batch_files(request):
        files = request.FILES.getlist("files")
        if not files:
            raise ValidationError({"files": "This value is required"})
        if len(files) > BATCH_UPLOAD_MAX_FILES:
            raise ValidationError({"files": f"At most {BATCH_UPLOAD_MAX_FILES} files are allowed"})
        if len(files) > 1 and sum(file.size for file in files) > BATCH_UPLOAD_MAX_TOTAL_SIZE:
            raise ValidationError(
                {"files": f"The files are over {BATCH_UPLOAD_MAX_TOTAL_SIZE // (1024 * 1024)} MB in total"}
            )
        return files

    def handle_dicom_batch_upload(self, imaging_study, files, study_uid, encounter, service_request, **kwargs):
        try:
            results = upload_dicom_batch(imaging_study, files, study_uid, encounter, service_request, **kwargs)
        except DicomUploadError as e:
            return Response(
                data={"errors": [{"type": "dicom_upload_error", "msg": e.message, **e.extra}]},
                status=e.status_code,
            )
        return Response(
            data={
                "study_uid": study_uid,
                "service_request_id": str(service_request.external_id) if service_request else None,
                "results": results,
            },
            status=status.HTTP_200_OK,
        )
