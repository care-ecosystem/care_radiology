import logging
from collections import defaultdict

from django.db.models import Case, CharField, Exists, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Cast

from care.emr.models.charge_item import ChargeItem
from care.emr.models.location import FacilityLocation
from care.emr.models.service_request import ServiceRequest
from care.emr.resources.charge_item.spec import ChargeItemResourceOptions, ChargeItemStatusOptions
from care_radiology.api.specs.external import WorklistDeviceSpec, WorklistLocationSpec
from care_radiology.constants import DICOM_CARE_TYPE
from care_radiology.models.imaging_study import ImagingStudy
from care_radiology.services.modality_service import active_available_devices
from care_radiology.settings import plugin_settings as settings
from care_radiology.utils.patient import get_patient_uhid

logger = logging.getLogger(__name__)

# The charge item statuses a service request's billing_status can take, least advanced first.
BILLING_STATUSES = (
    ChargeItemStatusOptions.billable.value,
    ChargeItemStatusOptions.billed.value,
    ChargeItemStatusOptions.paid.value,
)


def worklist_devices(facility, enabler=None):
    """
    The facility's active, available DICOM devices that are located in a room, by name. With `enabler`, only
    those connected to that DICOM Enabler.
    """
    devices = active_available_devices(facility).filter(care_type=DICOM_CARE_TYPE, current_location__isnull=False)
    if enabler is not None:
        devices = devices.filter(metadata__dicom_enabler=str(enabler.external_id))
    return list(devices.order_by("registered_name", "id"))


def service_request_charge_items(statuses):
    """The charge items of `statuses` raised for the outer query's service request."""
    return ChargeItem.objects.filter(
        service_resource=ChargeItemResourceOptions.service_request.value,
        service_resource_id=Cast(OuterRef("external_id"), CharField()),
        status__in=statuses,
    )


def billing_status():
    """
    The least advanced status in BILLING_STATUSES among the charge items raised for the service request, so a
    single unpaid charge item keeps it from being paid. Charge items of any other status (not_billable, aborted,
    entered_in_error) are left out, and a service request with none left is null.
    """
    rank = Case(
        *(When(status=status, then=Value(i)) for i, status in enumerate(BILLING_STATUSES)),
        output_field=IntegerField(),
    )
    return Subquery(
        service_request_charge_items(BILLING_STATUSES).order_by(rank).values("status")[:1],
        output_field=CharField(),
    )


def has_unpaid_charge_items():
    """Whether the service request has a charge item still to pay, so its billing status is neither paid nor null."""
    return Exists(
        service_request_charge_items([ChargeItemStatusOptions.billable.value, ChargeItemStatusOptions.billed.value])
    )


def get_service_requests(*, facility, location_ids=None, from_date=None, to_date=None, only_paid=False):
    """
    The facility's active service requests of the radiology category, each with its `billing_status`. With
    `location_ids`, only those whose activity definition lists one of them; none when it is empty. With
    `only_paid`, only those whose billing status is paid, or null as they have nothing to pay.
    """
    filters = Q(
        facility=facility,
        status="active",
        deleted=False,
        category=settings.CARE_RADIOLOGY_RADIOLOGY_CATEGORY,
    )

    if location_ids is not None:
        filters &= Q(activity_definition__locations__overlap=list(location_ids))

    if from_date:
        filters &= Q(created_date__gte=from_date)

    if to_date:
        filters &= Q(created_date__lte=to_date)

    logger.info(
        "Service Request filters - location_ids=%s, from_date=%s, to_date=%s, only_paid=%s, facility=%s",
        location_ids,
        from_date,
        to_date,
        only_paid,
        facility.external_id,
    )

    service_requests = (
        ServiceRequest.objects.filter(filters)
        .select_related("patient", "facility", "activity_definition", "requester")
        .annotate(
            accession_number=Subquery(
                ImagingStudy.objects.filter(service_request=OuterRef("pk")).values("accession_number")[:1]
            ),
            billing_status=billing_status(),
        )
    )
    if only_paid:
        service_requests = service_requests.filter(~has_unpaid_charge_items())
    return service_requests.order_by("-created_date")


def worklist_entries(service_requests, devices, location_ids=None):
    """
    Each service request with its activity definition's locations, each location with those of `devices` that
    are in it. With `location_ids`, only those of its locations.
    """
    sr_location_ids = {
        location_id
        for sr in service_requests
        for location_id in (sr.activity_definition.locations if sr.activity_definition else [])
    }
    location_ids = sr_location_ids if location_ids is None else sr_location_ids & location_ids

    devices_by_location = defaultdict(list)
    for device in devices:
        if device.current_location_id in location_ids:
            devices_by_location[device.current_location_id].append(WorklistDeviceSpec.serialize(device).to_json())

    locations = {
        location.id: WorklistLocationSpec.serialize(location, devices=devices_by_location[location.id]).to_json()
        for location in FacilityLocation.objects.filter(id__in=location_ids)
    }
    return [
        worklist_entry(
            sr,
            locations=[
                locations[i]
                for i in (sr.activity_definition.locations if sr.activity_definition else [])
                if i in locations
            ],
        )
        for sr in service_requests
    ]


def worklist_entry(sr, locations=()):
    ad = sr.activity_definition
    code = (ad.code or {}) if ad else {}
    body_site = (ad.body_site or {}) if ad else {}
    return {
        "service_request": {
            "id": sr.external_id,
            "name": ad.title if ad else None,
            "description": code.get("display"),
            "status": sr.status,
            "billing_status": sr.billing_status,
            "body_site": body_site.get("display"),
            "body_site_id": body_site.get("code"),
            "procedure_id": code.get("code"),
            "priority": sr.priority,
            "technician_instruction": sr.note,
            "patient_instruction": sr.patient_instruction,
            "date": sr.created_date,
            "accession_number": sr.accession_number,
            "referring_physician": sr.requester.full_name if sr.requester else None,
        },
        "locations": list(locations),
        "facility": {"id": sr.facility.external_id, "name": sr.facility.name},
        "patient": {
            "id": sr.patient.external_id,
            "name": sr.patient.name,
            "gender": sr.patient.gender,
            "age": sr.patient.age,
            "patient_uhid": get_patient_uhid(sr.patient),
        },
    }
