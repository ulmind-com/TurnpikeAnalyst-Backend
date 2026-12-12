"""Admin routes for the internship programme.

Three responsibilities: publish the project briefs, read submissions with
their automated review attached, and decide. Approving a submission is what
issues the certificate — the automated review informs that decision, it does
not make it.
"""

from __future__ import annotations

import io
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from motor.motor_asyncio import AsyncIOMotorDatabase
from PIL import Image

from pydantic import BaseModel, EmailStr, Field

from app.api.deps import get_current_admin
from app.core.config import settings
from app.crud import certificate as certificate_crud
from app.crud import internship as crud
from app.db.mongodb import get_db
from app.models.enums import InternshipStatus
from app.services.email import send_certificate_email, send_enrollment_email
from app.schemas.certificate import (
    CertificateResponse,
    CertificateTemplateCreate,
    CertificateTemplateResponse,
    CertificateTemplateUpdate,
    TemplateField,
)
from app.schemas.internship import (
    AdminDecision,
    EnrollmentResponse,
    InternshipSettings,
    InternshipSettingsUpdate,
    TrackCreate,
    TrackResponse,
    TrackUpdate,
)
from app.services.storage import StorageError, delete_file, fetch, store
from app.services.certificate_render import (
    CertificateRenderError,
    generate_certificate_number,
    render_certificate,
    render_completion_certificate_pdf,
    render_offer_letter_certificate,
)

logger = logging.getLogger("uvicorn.error")
router = APIRouter()

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


def _with_archive_url(enrollment: Dict[str, Any]) -> Dict[str, Any]:
    """Attach the archive download link an admin uses. The archive is served
    by the intern router's ownership-checked route, which also admits admins,
    so there is one download endpoint rather than two."""
    meta = enrollment.get("source_archive")
    if not meta:
        return enrollment
    return {
        **enrollment,
        "source_archive": {
            **meta,
            "download_url": (
                f"/api/v1/internship/me/enrollments/"
                f"{enrollment['_id']}/source-archive"
            ),
        },
    }


async def _attach_user(db: AsyncIOMotorDatabase, enrollment: Dict[str, Any]) -> Dict[str, Any]:
    """Join the intern's name + email onto a single submission for the admin."""
    uid = enrollment.get("user_id")
    user = None
    if uid and ObjectId.is_valid(uid):
        user = await db.users.find_one({"_id": ObjectId(uid)}, {"full_name": 1, "email": 1})
    user = user or {}
    fallback_email = uid[7:] if isinstance(uid, str) and uid.startswith("manual:") else None
    return {
        **enrollment,
        "user_name": enrollment.get("recipient_name_override") or user.get("full_name"),
        "user_email": user.get("email") or fallback_email,
    }


async def _attach_users(db: AsyncIOMotorDatabase, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Batch version of :func:`_attach_user` — one query for the whole page."""
    ids = [ObjectId(r["user_id"]) for r in rows if r.get("user_id") and ObjectId.is_valid(r["user_id"])]
    users: Dict[str, Dict[str, Any]] = {}
    if ids:
        async for u in db.users.find({"_id": {"$in": ids}}, {"full_name": 1, "email": 1}):
            users[str(u["_id"])] = u
    out: List[Dict[str, Any]] = []
    for r in rows:
        uid = r.get("user_id")
        u = users.get(str(uid)) or {}
        fallback_email = uid[7:] if isinstance(uid, str) and uid.startswith("manual:") else None
        out.append(
            {
                **r,
                "user_name": r.get("recipient_name_override") or u.get("full_name"),
                "user_email": u.get("email") or fallback_email,
            }
        )
    return out


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

@router.get("/settings", response_model=InternshipSettings)
async def read_settings(
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    return await crud.get_settings(db)


@router.patch("/settings", response_model=InternshipSettings)
async def write_settings(
    payload: InternshipSettingsUpdate,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    return await crud.update_settings(db, payload.model_dump(exclude_unset=True))


# --------------------------------------------------------------------------
# Tracks
# --------------------------------------------------------------------------

@router.get("/tracks", response_model=List[TrackResponse])
async def admin_list_tracks(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    return await crud.list_tracks(db, published_only=False, skip=skip, limit=limit)


@router.post("/tracks", response_model=TrackResponse, status_code=status.HTTP_201_CREATED)
async def admin_create_track(
    payload: TrackCreate,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    if await crud.get_track_by_slug(db, payload.slug, published_only=False):
        raise HTTPException(status_code=409, detail="A track with that slug already exists")
    return await crud.create_track(db, payload)


@router.put("/tracks/{track_id}", response_model=TrackResponse)
async def admin_update_track(
    track_id: str,
    payload: TrackUpdate,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    track = await crud.update_track(db, track_id, payload)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")
    return track


@router.delete("/tracks/{track_id}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete_track(
    track_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    if not await crud.delete_track(db, track_id):
        raise HTTPException(status_code=404, detail="Track not found")


# --------------------------------------------------------------------------
# Submissions
# --------------------------------------------------------------------------

@router.get("/submissions", response_model=List[EnrollmentResponse])
async def admin_list_submissions(
    status_filter: Optional[InternshipStatus] = Query(None, alias="status"),
    skip: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=500),
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    rows = await crud.list_enrollments(
        db,
        status=status_filter.value if status_filter else None,
        skip=skip,
        limit=limit,
    )
    return await _attach_users(db, [_with_archive_url(row) for row in rows])


@router.get("/submissions/{enrollment_id}", response_model=EnrollmentResponse)
async def admin_read_submission(
    enrollment_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    enrollment = await crud.get_enrollment(db, enrollment_id)
    if not enrollment:
        raise HTTPException(status_code=404, detail="Submission not found")
    return await _attach_user(db, _with_archive_url(enrollment))


@router.delete("/submissions/{enrollment_id}/source-archive", response_model=EnrollmentResponse)
async def admin_delete_source_archive(
    enrollment_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    current_admin: Dict[str, Any] = Depends(get_current_admin),
):
    """Permanently delete an intern's uploaded source archive (.zip) from
    Cloudinary/local storage and MongoDB to prevent storage bloat."""
    enrollment = await crud.get_enrollment(db, enrollment_id)
    if not enrollment:
        raise HTTPException(status_code=404, detail="Submission not found")

    meta = enrollment.get("source_archive")
    if meta and meta.get("storage_key"):
        try:
            await delete_file(
                meta["storage_key"],
                private=True,
                resource_type="raw",
                backend=meta.get("storage_backend"),
            )
        except StorageError as exc:
            logger.warning("Admin delete source archive storage warning: %s", exc)

    updated = await crud.set_enrollment_fields(
        db,
        enrollment_id,
        {"source_archive": None},
    )
    logger.info(
        "Admin %s deleted source archive for enrollment %s",
        current_admin.get("_id"),
        enrollment_id,
    )
    return await _attach_user(db, _with_archive_url(updated))


@router.post("/submissions/{enrollment_id}/decision", response_model=EnrollmentResponse)
async def admin_decide(
    enrollment_id: str,
    payload: AdminDecision,
    background: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db),
    current_admin: Dict[str, Any] = Depends(get_current_admin),
):
    """Approve or reject. Approval issues the certificate in the same call,
    so there is no window in which a submission is approved but the intern
    has nothing to show for it."""
    enrollment = await crud.get_enrollment(db, enrollment_id)
    if not enrollment:
        raise HTTPException(status_code=404, detail="Submission not found")

    decidable = {
        InternshipStatus.ENROLLED.value,
        InternshipStatus.UNDER_REVIEW.value,
        InternshipStatus.QUESTIONS_PENDING.value,
        InternshipStatus.REVIEW_FAILED.value,
        InternshipStatus.APPROVED.value,
    }
    if enrollment["status"] not in decidable:
        raise HTTPException(
            status_code=409,
            detail=f"A submission in state {enrollment['status']} cannot be decided.",
        )

    # The reviewer model cannot watch the recording, so an approval has to
    # carry a person's word that someone did. Without this the certificate
    # would be attesting to something nobody checked.
    if payload.approved and enrollment.get("submission") and not payload.demo_verified:
        raise HTTPException(
            status_code=422,
            detail="Confirm you watched the demo recording before approving.",
        )

    now = datetime.now(timezone.utc)
    changes: Dict[str, Any] = {
        "decision": {
            "approved": payload.approved,
            "notes": payload.notes,
            "demo_verified": payload.demo_verified,
            "decided_by": str(current_admin["_id"]),
            "decided_at": now,
        },
        "status": (
            InternshipStatus.APPROVED.value
            if payload.approved
            else InternshipStatus.REJECTED.value
        ),
    }

    if payload.start_date and payload.end_date:
        start_dt = _parse_iso_date(payload.start_date, "start_date")
        end_dt = _parse_iso_date(payload.end_date, "end_date")
        if end_dt < start_dt:
            raise HTTPException(
                status_code=422,
                detail="End date cannot be earlier than start date.",
            )
        calc_months = max(1, round((end_dt - start_dt).days / 30.0))
        duration_months = payload.duration_months or calc_months
        short_code = enrollment_id[-4:].upper() if len(enrollment_id) >= 4 else "0875"
        consignment_no = f"{short_code}/TPA{start_dt.year}"
        date_updates = {
            "enrolled_at": start_dt,
            "deadline_at": end_dt,
            "issue_date": start_dt,
            "duration_months": duration_months,
            "consignment_no": consignment_no,
            "manual_offer_letter": True,
        }
        changes.update(date_updates)
        enrollment = {**enrollment, **date_updates}
    elif payload.duration_months:
        changes["duration_months"] = payload.duration_months
        enrollment = {**enrollment, "duration_months": payload.duration_months}

    if payload.approved:
        certificate, cert_pdf_bytes = await _issue_certificate(db, enrollment)
        changes["certificate_id"] = certificate["_id"]

        try:
            user_doc = (
                await db.users.find_one({"_id": ObjectId(enrollment["user_id"])})
                if ObjectId.is_valid(enrollment.get("user_id", ""))
                else None
            )
            if user_doc and user_doc.get("email"):
                sub = enrollment.get("submission") or {}
                tech_raw = sub.get("technologies") or []
                tech_str = ", ".join(tech_raw) if isinstance(tech_raw, list) else str(tech_raw)
                college = (
                    user_doc.get("college_name")
                    or user_doc.get("college")
                    or user_doc.get("university")
                    or enrollment.get("college_name")
                )
                background.add_task(
                    send_certificate_email,
                    user_email=user_doc["email"],
                    user_name=enrollment.get("recipient_name_override") or user_doc.get("full_name") or "",
                    project_title=enrollment.get("project_title") or enrollment.get("track_title") or "Internship Project",
                    certificate_number=certificate.get("certificate_number") or "",
                    pdf_url=certificate.get("pdf_url") or "",
                    enrollment_id=str(enrollment["_id"]),
                    consignment_no=certificate.get("consignment_no"),
                    issued_at=certificate.get("issued_at"),
                    enrolled_at=enrollment.get("enrolled_at"),
                    deadline_at=enrollment.get("deadline_at"),
                    duration_months=enrollment.get("duration_months"),
                    college_name=college,
                    technologies=tech_str,
                    certificate_pdf_bytes=cert_pdf_bytes,
                    include_offer_letter_pdf=True,
                )
        except Exception as mail_exc:
            logger.warning("Could not queue certificate email for %s: %s", enrollment_id, mail_exc)

    # Once a submission is decided (approved or rejected) the source archive has
    # served its purpose — the automated review already read it, and a decision
    # is terminal. Deleting it here keeps storage from accumulating a zip per
    # intern forever; the full source stays available on the intern's GitHub
    # repositories. Best-effort: a storage hiccup must not fail the decision.
    meta = enrollment.get("source_archive")
    if meta and meta.get("storage_key"):
        try:
            await delete_file(
                meta["storage_key"],
                private=True,
                resource_type="raw",
                backend=meta.get("storage_backend"),
            )
        except StorageError as exc:
            logger.warning("Could not delete source archive on decision for %s: %s", enrollment_id, exc)
    changes["source_archive"] = None

    updated = await crud.set_enrollment_fields(db, enrollment_id, changes)
    return await _attach_user(db, _with_archive_url(updated))


async def _issue_certificate(
    db: AsyncIOMotorDatabase, enrollment: Dict[str, Any]
) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """Render and record (or refresh) the certificate for an approved submission."""
    enr_raw = enrollment["_id"]
    enr_oid = ObjectId(enr_raw) if ObjectId.is_valid(str(enr_raw)) else None
    enr_filters: List[Dict[str, Any]] = [{"enrollment_id": str(enr_raw)}]
    if enr_oid is not None:
        enr_filters.append({"enrollment_id": enr_oid})
    existing = await db.certificates.find_one({"$or": enr_filters})

    template = await certificate_crud.get_active_template(db)
    template_id = template["_id"] if template else None

    user = (
        await db.users.find_one({"_id": ObjectId(enrollment["user_id"])})
        if ObjectId.is_valid(enrollment["user_id"])
        else None
    )
    recipient_name = enrollment.get("recipient_name_override") or (user or {}).get("full_name") or "Turnpike Intern"
    project_title = enrollment.get("project_title") or enrollment.get("track_title") or "Project"

    enrolled_at = enrollment.get("enrolled_at")
    if isinstance(enrolled_at, str):
        try:
            enrolled_at = datetime.fromisoformat(enrolled_at.replace("Z", "+00:00"))
        except ValueError:
            enrolled_at = None
    deadline_at = enrollment.get("deadline_at")
    if isinstance(deadline_at, str):
        try:
            deadline_at = datetime.fromisoformat(deadline_at.replace("Z", "+00:00"))
        except ValueError:
            deadline_at = None

    start_date = (
        enrolled_at.strftime("%d %B %Y")
        if isinstance(enrolled_at, datetime)
        else datetime.now(timezone.utc).strftime("%d %B %Y")
    )
    end_date = deadline_at.strftime("%d %B %Y") if isinstance(deadline_at, datetime) else None
    months = enrollment.get("duration_months") or 1
    duration_label = f"{months} Month" + ("s" if months > 1 else "")

    number = existing["certificate_number"] if existing else generate_certificate_number()
    issued_dt = deadline_at if isinstance(deadline_at, datetime) else datetime.now(timezone.utc)
    short_code = number.split("-")[-1][:4] if "-" in number else "0875"
    consignment_no = enrollment.get("consignment_no") or (existing or {}).get("consignment_no") or f"{short_code}/TPA{issued_dt.year}"

    try:
        pdf = render_completion_certificate_pdf(
            recipient_name=recipient_name,
            certificate_number=number,
            start_date=start_date,
            end_date=end_date,
            duration_label=duration_label,
            project_title=project_title,
        )
        stored_pdf = await store(
            pdf,
            folder="certificates",
            filename=f"{number}.pdf",
            private=False,
            resource_type="raw",
        )
    except (CertificateRenderError, StorageError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    pdf_url = stored_pdf.url or f"/api/v1/internship/certificates/{number}/download"

    if existing:
        update_doc = {
            "consignment_no": consignment_no,
            "recipient_name": recipient_name,
            "track_title": project_title,
            "issued_at": issued_dt,
            "started_at": enrolled_at,
            "ended_at": deadline_at,
            "duration_months": months,
            "pdf_url": pdf_url,
            "revoked": False,
            "revoked_reason": None,
        }
        await db.certificates.update_one({"_id": existing["_id"]}, {"$set": update_doc})
        return {**existing, **update_doc, "_id": str(existing["_id"])}, pdf

    created_cert = await certificate_crud.create_certificate(
        db,
        {
            "certificate_number": number,
            "consignment_no": consignment_no,
            "recipient_name": recipient_name,
            "user_id": enrollment["user_id"],
            "enrollment_id": enr_oid or str(enr_raw),
            "track_title": project_title,
            "template_id": template_id,
            "issued_at": issued_dt,
            "started_at": enrolled_at,
            "ended_at": deadline_at,
            "duration_months": months,
            "pdf_url": pdf_url,
            "revoked": False,
            "revoked_reason": None,
        },
    )
    return created_cert, pdf


# --------------------------------------------------------------------------
# Certificate templates
# --------------------------------------------------------------------------

@router.get("/certificate-templates", response_model=List[CertificateTemplateResponse])
async def admin_list_templates(
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    return await certificate_crud.list_templates(db)


@router.post("/certificate-templates/background")
async def admin_upload_background(
    file: UploadFile = File(...),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    """Store a certificate background and report its pixel size.

    The editor needs the real dimensions to place fields against, so they are
    measured here rather than trusted from the client.
    """
    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=415,
            detail="Background must be a PNG, JPEG or WebP image.",
        )

    payload = await file.read()
    if len(payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Background must be 10 MB or smaller.")

    # The client-supplied filename never reaches the filesystem; only its
    # extension is kept, and the stored name is generated.
    suffix = Path(file.filename or "").suffix.lower()
    if not re.fullmatch(r"\.(png|jpe?g|webp)", suffix):
        suffix = ".png"
    stored_name = f"{uuid.uuid4().hex}{suffix}"

    # Measured before storing, so a file that is not really an image never
    # reaches the bucket.
    try:
        with Image.open(io.BytesIO(payload)) as image:
            width, height = image.size
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"Unreadable image: {exc}") from exc

    try:
        stored = await store(
            payload,
            folder="certificate-templates",
            filename=stored_name,
            private=False,
        )
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "background_url": stored.url or f"/uploads/certificate-templates/{stored_name}",
        "storage_key": stored.key,
        "width": width,
        "height": height,
    }


@router.post(
    "/certificate-templates",
    response_model=CertificateTemplateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def admin_create_template(
    payload: CertificateTemplateCreate,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    return await certificate_crud.create_template(db, payload)


@router.put("/certificate-templates/{template_id}", response_model=CertificateTemplateResponse)
async def admin_update_template(
    template_id: str,
    payload: CertificateTemplateUpdate,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    template = await certificate_crud.update_template(db, template_id, payload)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    return template


@router.delete("/certificate-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete_template(
    template_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    if not await certificate_crud.delete_template(db, template_id):
        raise HTTPException(status_code=404, detail="Template not found")


@router.post("/certificate-templates/{template_id}/preview")
async def admin_preview_template(
    template_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    """Render the template with sample values so the admin can check
    placement before any real certificate is issued."""
    template = await certificate_crud.get_template(db, template_id)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    preview_name = f"preview-{template_id}.pdf"
    try:
        background = await fetch(
            template.get("storage_key") or template["background_url"], private=False
        )
        pdf = render_certificate(
            background=background,
            width=template["width"],
            height=template["height"],
            fields=[TemplateField(**field) for field in template.get("fields", [])],
            values={
                "recipient_name": "Ananya Chatterjee",
                "project_title": "Shipment Trace API",
                "duration": "2 months",
                "track_title": "Shipment Trace API",
                "issued_on": datetime.now(timezone.utc).strftime("%d %B %Y"),
                "certificate_number": "TA-2026-PREVIEW01",
            },
        )
        stored_preview = await store(
            pdf, folder="certificates", filename=preview_name, private=False, resource_type="raw"
        )
    except (CertificateRenderError, StorageError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"preview_url": stored_preview.url or f"/uploads/certificates/{preview_name}"}


# --------------------------------------------------------------------------
# Issued certificates
# --------------------------------------------------------------------------

@router.get("/certificates", response_model=List[CertificateResponse])
async def admin_list_certificates(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    cursor = db.certificates.find().sort("issued_at", -1).skip(skip).limit(limit)
    return [{**doc, "_id": str(doc["_id"])} async for doc in cursor]


@router.post("/certificates/{certificate_id}/revoke", response_model=CertificateResponse)
async def admin_revoke_certificate(
    certificate_id: str,
    reason: str = Query(..., min_length=3, max_length=500),
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    certificate = await certificate_crud.revoke_certificate(db, certificate_id, reason)
    if not certificate:
        raise HTTPException(status_code=404, detail="Certificate not found")
    return certificate


# --------------------------------------------------------------------------
# Manual / Custom Offer Letter Issuing & Email Dispatch
# --------------------------------------------------------------------------

class ManualOfferLetterRequest(BaseModel):
    user_id: Optional[str] = None
    recipient_name: str = Field(..., min_length=2, max_length=150)
    email: EmailStr
    project_title: str = Field(..., min_length=2, max_length=200)
    college_name: Optional[str] = Field(default="Haldia Institute of Technology", max_length=200)
    start_date: str = Field(..., description="YYYY-MM-DD")
    end_date: str = Field(..., description="YYYY-MM-DD")
    issue_date: Optional[str] = Field(default=None, description="YYYY-MM-DD")
    duration_months: Optional[int] = Field(default=None, ge=1, le=24)
    technologies: List[str] = Field(default_factory=list)


def _parse_iso_date(raw: str, field_name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid {field_name} format. Use YYYY-MM-DD.") from exc


@router.post("/offer-letters/send")
async def admin_send_offer_letter(
    payload: ManualOfferLetterRequest,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    """Create or update an internship enrollment with custom/backdated dates and
    immediately email the official QR-verified Internship Offer Letter PDF."""
    start_dt = _parse_iso_date(payload.start_date, "start_date")
    end_dt = _parse_iso_date(payload.end_date, "end_date")
    if end_dt < start_dt:
        raise HTTPException(status_code=422, detail="End date cannot be earlier than start date.")

    issue_dt = _parse_iso_date(payload.issue_date, "issue_date") if payload.issue_date else start_dt

    calc_months = max(1, round((end_dt - start_dt).days / 30.0))
    duration_months = payload.duration_months or calc_months

    clean_email = payload.email.strip().lower()
    clean_name = payload.recipient_name.strip()
    clean_college = (payload.college_name or "Haldia Institute of Technology").strip()

    user_doc = None
    if payload.user_id and ObjectId.is_valid(payload.user_id):
        user_doc = await db.users.find_one({"_id": ObjectId(payload.user_id)})
    if not user_doc:
        user_doc = await db.users.find_one({"email": clean_email})

    user_id_str = str(user_doc["_id"]) if user_doc else f"manual:{clean_email}"

    existing_enr = await db.internship_enrollments.find_one(
        {
            "user_id": user_id_str,
            "project_title": payload.project_title.strip(),
        }
    )

    techs = [t.strip() for t in payload.technologies if t.strip()]
    now = datetime.now(timezone.utc)

    if existing_enr:
        enr_id = str(existing_enr["_id"])
        short_code = enr_id[-4:].upper()
        consignment_no = existing_enr.get("consignment_no") or f"{short_code}/TPA{issue_dt.year}"
        update_fields: Dict[str, Any] = {
            "status": InternshipStatus.ENROLLED.value,
            "manual_offer_letter": True,
            "enrolled_at": start_dt,
            "deadline_at": end_dt,
            "issue_date": issue_dt,
            "duration_months": duration_months,
            "recipient_name_override": clean_name,
            "college_name": clean_college,
            "consignment_no": consignment_no,
            "updated_at": now,
        }
        if techs:
            update_fields["custom_technologies"] = techs
        await db.internship_enrollments.update_one(
            {"_id": existing_enr["_id"]},
            {"$set": update_fields},
        )
    else:
        doc = {
            "user_id": user_id_str,
            "mode": "OWN",
            "duration_months": duration_months,
            "project_title": payload.project_title.strip(),
            "project_summary": f"Long Term Internship in {payload.project_title.strip()}",
            "track_id": None,
            "track_title": None,
            "track_slug": None,
            "status": InternshipStatus.ENROLLED.value,
            "manual_offer_letter": True,
            "enrolled_at": start_dt,
            "deadline_at": end_dt,
            "issue_date": issue_dt,
            "recipient_name_override": clean_name,
            "college_name": clean_college,
            "custom_technologies": techs,
            "submission": None,
            "ai_review": None,
            "questions": [],
            "answer_analysis": None,
            "decision": None,
            "certificate_id": None,
            "review_error": None,
        }
        res = await db.internship_enrollments.insert_one(doc)
        enr_id = str(res.inserted_id)
        short_code = enr_id[-4:].upper()
        consignment_no = f"{short_code}/TPA{issue_dt.year}"
        await db.internship_enrollments.update_one(
            {"_id": res.inserted_id},
            {"$set": {"consignment_no": consignment_no}},
        )

    sent = await send_enrollment_email(
        user_email=clean_email,
        user_name=clean_name,
        project_title=payload.project_title.strip(),
        duration_months=duration_months,
        deadline_at=end_dt,
        enrollment_id=enr_id,
        enrolled_at=start_dt,
        college_name=clean_college,
        custom_consignment_no=consignment_no,
        custom_issue_date=issue_dt,
        technologies=", ".join(techs),
    )

    return {
        "sent": sent,
        "enrollment_id": enr_id,
        "consignment_no": consignment_no,
        "verify_id": f"OL-{enr_id}",
        "recipient_name": clean_name,
        "email": clean_email,
    }


@router.post("/certificates/send")
async def admin_send_certificate(
    payload: ManualOfferLetterRequest,
    db: AsyncIOMotorDatabase = Depends(get_db),
    _: Dict[str, Any] = Depends(get_current_admin),
):
    """Issue or update a QR-verified Completion Certificate with exact start/end dates
    and email the Elegant Teal certificate PDF directly to the student."""
    start_dt = _parse_iso_date(payload.start_date, "start_date")
    end_dt = _parse_iso_date(payload.end_date, "end_date")
    if end_dt < start_dt:
        raise HTTPException(status_code=422, detail="End date cannot be earlier than start date.")

    issue_dt = _parse_iso_date(payload.issue_date, "issue_date") if payload.issue_date else end_dt
    calc_months = max(1, round((end_dt - start_dt).days / 30.0))
    duration_months = payload.duration_months or calc_months

    clean_email = payload.email.strip().lower()
    clean_name = payload.recipient_name.strip()
    clean_college = (payload.college_name or "Haldia Institute of Technology").strip()
    clean_project = payload.project_title.strip()

    user_doc = None
    if payload.user_id and ObjectId.is_valid(payload.user_id):
        user_doc = await db.users.find_one({"_id": ObjectId(payload.user_id)})
    if not user_doc:
        user_doc = await db.users.find_one({"email": clean_email})

    user_id_str = str(user_doc["_id"]) if user_doc else f"manual:{clean_email}"

    existing_enr = await db.internship_enrollments.find_one(
        {"user_id": user_id_str, "project_title": clean_project}
    )
    if existing_enr:
        enr_oid = existing_enr["_id"]
        enr_id = str(enr_oid)
        short_code = enr_id[-4:].upper()
        consignment_no = existing_enr.get("consignment_no") or f"{short_code}/TPA{start_dt.year}"
        await db.internship_enrollments.update_one(
            {"_id": enr_oid},
            {
                "$set": {
                    "enrolled_at": start_dt,
                    "deadline_at": end_dt,
                    "duration_months": duration_months,
                    "recipient_name_override": clean_name,
                    "college_name": clean_college,
                    "consignment_no": consignment_no,
                    "manual_offer_letter": True,
                }
            },
        )
    else:
        res = await db.internship_enrollments.insert_one(
            {
                "user_id": user_id_str,
                "mode": "OWN",
                "duration_months": duration_months,
                "project_title": clean_project,
                "project_summary": f"Long Term Internship in {clean_project}",
                "status": InternshipStatus.APPROVED.value,
                "manual_offer_letter": True,
                "enrolled_at": start_dt,
                "deadline_at": end_dt,
                "issue_date": start_dt,
                "recipient_name_override": clean_name,
                "college_name": clean_college,
                "custom_technologies": [t.strip() for t in payload.technologies if t.strip()],
            }
        )
        enr_oid = res.inserted_id
        enr_id = str(enr_oid)
        short_code = enr_id[-4:].upper()
        consignment_no = f"{short_code}/TPA{start_dt.year}"
        await db.internship_enrollments.update_one(
            {"_id": enr_oid},
            {"$set": {"consignment_no": consignment_no}},
        )

    existing_cert = await db.certificates.find_one({"enrollment_id": enr_oid})
    if not existing_cert:
        existing_cert = await db.certificates.find_one({"enrollment_id": enr_id})
    cert_number = existing_cert["certificate_number"] if existing_cert else generate_certificate_number()

    duration_label = f"{duration_months} Month" + ("s" if duration_months > 1 else "")
    pdf_bytes = render_completion_certificate_pdf(
        recipient_name=clean_name,
        certificate_number=cert_number,
        start_date=start_dt.strftime("%d %B %Y"),
        end_date=end_dt.strftime("%d %B %Y"),
        duration_label=duration_label,
        project_title=clean_project,
    )
    stored_pdf = await store(
        pdf_bytes,
        folder="certificates",
        filename=f"{cert_number}.pdf",
        private=False,
        resource_type="raw",
    )
    pdf_url = stored_pdf.url or f"/api/v1/internship/certificates/{cert_number}/download"

    if existing_cert:
        await db.certificates.update_one(
            {"_id": existing_cert["_id"]},
            {
                "$set": {
                    "recipient_name": clean_name,
                    "track_title": clean_project,
                    "consignment_no": consignment_no,
                    "issued_at": issue_dt,
                    "started_at": start_dt,
                    "ended_at": end_dt,
                    "duration_months": duration_months,
                    "pdf_url": pdf_url,
                    "revoked": False,
                    "revoked_reason": None,
                }
            },
        )
    else:
        created_cert = await certificate_crud.create_certificate(
            db,
            {
                "certificate_number": cert_number,
                "consignment_no": consignment_no,
                "recipient_name": clean_name,
                "user_id": user_id_str,
                "enrollment_id": enr_oid,
                "track_title": clean_project,
                "template_id": None,
                "issued_at": issue_dt,
                "started_at": start_dt,
                "ended_at": end_dt,
                "duration_months": duration_months,
                "pdf_url": pdf_url,
                "revoked": False,
                "revoked_reason": None,
            },
        )
        await db.internship_enrollments.update_one(
            {"_id": enr_oid},
            {"$set": {"certificate_id": created_cert["_id"]}},
        )

    sent = await send_certificate_email(
        user_email=clean_email,
        user_name=clean_name,
        project_title=clean_project,
        certificate_number=cert_number,
        pdf_url=pdf_url,
        enrollment_id=enr_id,
        consignment_no=consignment_no,
        issued_at=issue_dt,
        enrolled_at=start_dt,
        deadline_at=end_dt,
        duration_months=duration_months,
        college_name=clean_college,
        technologies=", ".join(payload.technologies),
        certificate_pdf_bytes=pdf_bytes,
    )

    return {
        "sent": sent,
        "certificate_number": cert_number,
        "enrollment_id": enr_id,
        "consignment_no": consignment_no,
        "recipient_name": clean_name,
        "email": clean_email,
        "verify_url": f"{settings.SITE_PUBLIC_URL.rstrip('/')}/verify/{cert_number}",
    }

