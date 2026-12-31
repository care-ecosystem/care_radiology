import logging

from django.db.models import Exists, OuterRef, Prefetch, Q
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from care.emr.api.viewsets.base import EMRBaseViewSet, EMRListMixin, EMRRetrieveMixin, EMRUpdateMixin
from care.emr.models.diagnostic_report import DiagnosticReport
from care.emr.models.encounter import Encounter
from care.emr.models.patient import Patient
from care.emr.models.service_request import ServiceRequest
from care.emr.resources.service_request.spec import ServiceRequestStatusChoices
from care.security.authorization.base import AuthorizationController
from care.utils.shortcuts import get_object_or_404
from care_radiology.api.specs.dicom import DicomStudyArchiveSpec, DicomStudyArchiveStateSpec
from care_radiology.api.specs.imaging_study import (
    ImagingStudyArchivedReadSpec,
    ImagingStudyReadSpec,
    ImagingStudyRetrieveSpec,
    ImagingStudyUpdateSpec,
)
from care_radiology.api.specs.upload import (
    ImagingStudyUploadResponseSpec,
    ImagingStudyUploadSpec,
    ImagingStudyValidateResponseSpec,
    ImagingStudyValidateSpec,
)
from care_radiology.api.viewsets.mixins import DicomUploadMixin
from care_radiology.models.dicom_study import DicomStudy
from care_radiology.models.imaging_study import ImagingStudy
from care_radiology.services.batch_upload_service import find_imaging_study, validate_studies
from care_radiology.services.dicom_service import (
    DicomUploadError,
    PacsDeleteError,
    archive_study,
    fetch_studies,
)
from care_radiology.settings import plugin_settings

logger = logging.getLogger(__name__)


class ImagingStudyFilters(filters.FilterSet):
    encounter = filters.UUIDFilter(field_name="encounter__external_id")


@extend_schema(tags=["Radiology: Imaging Study"])
class ImagingStudyViewSet(DicomUploadMixin, EMRListMixin, EMRRetrieveMixin, EMRUpdateMixin, EMRBaseViewSet):
    database_model = ImagingStudy
    pydantic_read_model = ImagingStudyReadSpec
    pydantic_retrieve_model = ImagingStudyRetrieveSpec
    pydantic_update_model = ImagingStudyUpdateSpec
    lookup_field = "service_request__external_id"
    filterset_class = ImagingStudyFilters
    filter_backends = [filters.DjangoFilterBackend]

    def get_patient(self):
        return get_object_or_404(Patient, external_id=self.kwargs["patient_external_id"])

    def authorize_write_radiology_data(self, facility):
        if not AuthorizationController.call("can_write_radiology_data", self.request.user, facility):
            raise PermissionDenied("You do not have permission to write radiology data for this facility")

    def authorize_retrieve(self, model_instance):
        service_request = model_instance.service_request
        if not AuthorizationController.call("can_read_service_request", self.request.user, service_request):
            raise PermissionDenied("You do not have permission to view this service request")
        if not AuthorizationController.call("can_read_radiology_data", self.request.user, service_request.facility):
            raise PermissionDenied("You do not have permission to read radiology data for this facility")

    def authorize_update(self, request_obj, model_instance):
        self.authorize_write_radiology_data(model_instance.service_request.facility)

    def list(self, request, *args, **kwargs):
        # The PACS details of every study on the page are fetched in one parallel pool.
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(self.filter_queryset(self.get_queryset()), request)
        pacs_details = fetch_studies([study for imaging_study in page for study in imaging_study.studies.all()])
        return paginator.get_paginated_response(
            [ImagingStudyArchivedReadSpec.serialize(obj, pacs_details=pacs_details).to_json() for obj in page]
        )

    def get_queryset(self):
        patient = self.get_patient()

        archive_state = "active"
        if self.action in ("list", "retrieve"):
            archive_state = self.request.query_params.get("archive_state", "").lower() or None
            if archive_state not in (None, "active", "archived"):
                raise ValidationError({"archive_state": "Must be one of active, archived"})
        archived_only = archive_state == "archived"
        studies = DicomStudy.objects.select_related("created_by", "updated_by").order_by("-created_date")
        if archive_state is None:
            studies = studies.select_related("archived_by")
        elif archived_only:
            studies = studies.select_related("archived_by").filter(is_archived=True)
        else:
            studies = studies.filter(is_archived=False)

        queryset = (
            super()
            .get_queryset()
            .filter(Q(service_request__isnull=True) | Q(service_request__deleted=False), patient=patient)
            .select_related("encounter", "service_request__facility")
            .prefetch_related(Prefetch("studies", queryset=studies))
        )
        if self.action != "list":
            return queryset.select_related(
                "service_request__encounter__patient",
                "service_request__activity_definition",
                "service_request__healthcare_service",
            )

        encounter_id = self.request.query_params.get("encounter")
        if not encounter_id:
            raise ValidationError("encounter is required")
        encounter = get_object_or_404(Encounter, external_id=encounter_id, patient=patient)
        if not AuthorizationController.call("can_view_service_request_for_encounter", self.request.user, encounter):
            raise PermissionDenied("You do not have permission to view service requests for this encounter")
        if not AuthorizationController.call("can_read_radiology_data", self.request.user, encounter.facility):
            raise PermissionDenied("You do not have permission to read radiology data for this facility")

        has_archived_study = Exists(DicomStudy.objects.filter(imaging_study=OuterRef("pk"), is_archived=True))
        if archived_only:
            queryset = queryset.filter(has_archived_study)

        visible = Q(service_request__isnull=True) | Q(
            service_request__status__in=[
                ServiceRequestStatusChoices.active,
                ServiceRequestStatusChoices.completed,
            ]
        )
        if archive_state != "active":
            visible |= has_archived_study

        return queryset.filter(visible, encounter=encounter).prefetch_related(
            Prefetch(
                "service_request__diagnosticreport_set",
                queryset=DiagnosticReport.objects.order_by("-created_date"),
            )
        )

    def get_upload_target(self, encounter_id, service_request_id):
        """The encounter and service request (None without an id) an upload is for, once the user may write to them."""
        patient = self.get_patient()
        encounter = get_object_or_404(
            Encounter.objects.select_related("facility"), external_id=encounter_id, patient=patient
        )
        if not service_request_id:
            self.authorize_write_radiology_data(encounter.facility)
            return encounter, None

        service_request = get_object_or_404(
            ServiceRequest.objects.select_related("facility", "imaging_study"),
            external_id=service_request_id,
            patient=patient,
        )
        if service_request.encounter_id != encounter.id:
            raise ValidationError({"service_request_id": "Service request does not belong to this encounter"})
        self.authorize_write_radiology_data(service_request.facility)
        return encounter, service_request

    # Checks the selected studies before the browser sends any file. Saves nothing.
    @extend_schema(request=ImagingStudyValidateSpec, responses={200: ImagingStudyValidateResponseSpec})
    @action(detail=False, methods=["post"], url_path="validate", url_name="validate")
    def validate_upload(self, request, *args, **kwargs):
        request_data = ImagingStudyValidateSpec.model_validate(request.data)
        encounter, service_request = self.get_upload_target(request_data.encounter_id, request_data.service_request_id)
        try:
            result = validate_studies(find_imaging_study(encounter, service_request), request_data.studies)
        except DicomUploadError as e:
            logger.warning("Could not validate the studies: %s", e.message)
            return Response(
                data={"errors": [{"type": "pacs_unavailable", "msg": "Could not reach the PACS, try again later"}]},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(result, status=status.HTTP_200_OK)

    # Several `files` of one study, with a result per file.
    @extend_schema(responses={200: ImagingStudyUploadResponseSpec})
    @action(detail=False, methods=["post"])
    def upload(self, request, *args, **kwargs):
        request_data = ImagingStudyUploadSpec.model_validate(dict(request.data.items()))
        files = self.get_batch_files(request)
        encounter, service_request = self.get_upload_target(request_data.encounter_id, request_data.service_request_id)
        imaging_study = find_imaging_study(encounter, service_request)
        accession_number = None
        if service_request and plugin_settings.CARE_RADIOLOGY_VALIDATE_ACCESSION_NUMBER:
            # Without one yet, no file can match.
            accession_number = imaging_study.accession_number or ""
        return self.handle_dicom_batch_upload(
            imaging_study,
            files,
            request_data.study_uid,
            encounter,
            service_request,
            accession_number=accession_number,
            user=request.user,
        )

    @extend_schema(request=DicomStudyArchiveSpec, responses={200: DicomStudyArchiveStateSpec})
    @action(detail=False, methods=["post"], url_path=r"(?P<study_id>[^/.]+)/archive")
    def archive(self, request, *args, study_id=None, **kwargs):
        study = get_object_or_404(
            DicomStudy.objects.select_related(
                "imaging_study__service_request__facility",
                "imaging_study__encounter__facility",
                "created_by",
            ),
            external_id=study_id,
            imaging_study__patient=self.get_patient(),
            is_archived=False,
        )
        request_data = DicomStudyArchiveSpec(**request.data)
        imaging_study = study.imaging_study
        if imaging_study.service_request:
            self.authorize_write_radiology_data(imaging_study.service_request.facility)
        else:
            self.authorize_write_radiology_data(imaging_study.encounter.facility)

        try:
            archive_study(study, request_data.archive_reason, archived_by=request.user)
        except PacsDeleteError as e:
            return Response(
                data={"errors": [{"type": "pacs_delete_error", "msg": e.message, **e.extra}]},
                status=e.status_code,
            )
        return Response(DicomStudyArchiveStateSpec.serialize(study).to_json(), status=status.HTTP_200_OK)
