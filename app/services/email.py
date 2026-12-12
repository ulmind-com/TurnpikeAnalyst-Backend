"""Transactional email service powered by Resend.

Sends branded, responsive notifications for the internship & account lifecycle:
1. Welcome / Account Registered (manual, Google, or Apple sign-up).
2. Project Enrolled / Clock Started.
3. Automated Review Finished & Follow-Up Questions Waiting.
4. Certificate Issued / Submission Approved (includes certificate number & links).

The markup is assembled with the :mod:`app.services.html_builder` element
builder — there is no literal HTML in this module; every element is a Python
call and user-supplied text is escaped automatically.

If RESEND_API_KEY is not configured, the service logs the email payload and
returns cleanly rather than crashing the caller.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.services.html_builder import Node, document, el, raw

logger = logging.getLogger("uvicorn.error")

RESEND_ENDPOINT = "https://api.resend.com/emails"
TIMEOUT = httpx.Timeout(15.0)

# Reused inline styles (email clients require inline CSS; these are data, not markup).
_CARD_PANEL = (
    "background-color: #162032; border: 1px solid #1E293B; border-radius: 14px;"
    " padding: 18px; margin: 20px 0;"
)
_HEAD_CSS = (
    "body, table, td, a { -webkit-text-size-adjust: 100%; -ms-text-size-adjust: 100%; }"
    " table, td { mso-table-lspace: 0pt; mso-table-rspace: 0pt; }"
    " img { -ms-interpolation-mode: bicubic; border: 0; outline: none; text-decoration: none; }"
)


def _base_email_template(
    *,
    preheader: str,
    headline: str,
    content: List[Node],
    action_text: Optional[str] = None,
    action_url: Optional[str] = None,
    footer_note: Optional[str] = None,
) -> str:
    """Ultra-premium dark/slate email shell, built as Python elements."""
    site_url = settings.SITE_PUBLIC_URL.rstrip("/")
    btn_url = action_url or site_url

    action_block: Node = None
    if action_text and action_url:
        action_block = el(
            "table",
            el(
                "tr",
                el(
                    "td",
                    el(
                        "a",
                        f"{action_text} →",
                        href=btn_url,
                        target="_blank",
                        style=(
                            "display: inline-block; background: linear-gradient(135deg, #0284c7 0%, #0369a1 100%);"
                            " color: #ffffff; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;"
                            " font-size: 14px; font-weight: 600; text-decoration: none; padding: 13px 28px;"
                            " border-radius: 9999px; box-shadow: 0 4px 14px rgba(2, 132, 199, 0.35);"
                        ),
                    ),
                    align="left",
                ),
            ),
            role="presentation",
            border="0",
            cellpadding="0",
            cellspacing="0",
            style="margin: 28px 0 20px 0;",
        )

    footer_content = footer_note or "Turnpike Analyst Enterprise Content & Automation Platform."

    header_row = el(
        "tr",
        el(
            "td",
            el(
                "table",
                el(
                    "tr",
                    el(
                        "td",
                        el("span", "Turnpike", style="font-size: 20px; font-weight: 800; letter-spacing: -0.02em; color: #38BDF8;"),
                        el("span", "Analyst", style="font-size: 20px; font-weight: 700; color: #F8FAFC;"),
                    ),
                    el(
                        "td",
                        el(
                            "span",
                            "Official Notice",
                            style=(
                                "display: inline-block; background-color: rgba(56, 189, 248, 0.1);"
                                " border: 1px solid rgba(56, 189, 248, 0.3); border-radius: 9999px; padding: 4px 12px;"
                                " font-size: 11px; font-weight: 600; color: #38BDF8; text-transform: uppercase; letter-spacing: 0.08em;"
                            ),
                        ),
                        align="right",
                    ),
                ),
                role="presentation",
                border="0",
                cellpadding="0",
                cellspacing="0",
                width="100%",
            ),
            style="padding: 32px 36px; border-bottom: 1px solid #1F2937; background: linear-gradient(180deg, #162032 0%, #111827 100%);",
        ),
    )

    body_row = el(
        "tr",
        el(
            "td",
            el("h1", headline, style="margin: 0 0 16px 0; font-size: 22px; font-weight: 700; line-height: 1.3; color: #F8FAFC;"),
            el("div", *content, style="font-size: 14px; line-height: 1.65; color: #94A3B8;"),
            action_block,
            style="padding: 36px 36px 28px 36px;",
        ),
    )

    footer_row = el(
        "tr",
        el(
            "td",
            el("p", footer_content, style="margin: 0 0 8px 0; font-size: 12px; color: #64748B;"),
            el(
                "p",
                f"© {datetime.now().year} Turnpike Analyst. All rights reserved. Do not reply directly to this automated email.",
                style="margin: 0; font-size: 11px; color: #475569;",
            ),
            style="padding: 24px 36px; background-color: #0D131F; border-top: 1px solid #1F2937; text-align: center;",
        ),
    )

    card = el(
        "table",
        header_row,
        body_row,
        footer_row,
        role="presentation",
        border="0",
        cellpadding="0",
        cellspacing="0",
        width="100%",
        style="max-width: 600px; background-color: #111827; border: 1px solid #1F2937; border-radius: 24px; overflow: hidden; box-shadow: 0 20px 40px rgba(0, 0, 0, 0.45);",
    )

    outer = el(
        "table",
        el("tr", el("td", card, align="center", style="padding: 40px 16px;")),
        role="presentation",
        border="0",
        cellpadding="0",
        cellspacing="0",
        width="100%",
        style="background-color: #0B0F19;",
    )

    head = el(
        "head",
        el("meta", charset="UTF-8"),
        el("meta", name="viewport", content="width=device-width, initial-scale=1.0"),
        el("title", headline),
        el("style", raw(_HEAD_CSS)),
    )

    preheader_span = el(
        "span",
        preheader,
        style="display: none; font-size: 1px; color: #0B0F19; line-height: 1px; max-height: 0px; max-width: 0px; opacity: 0; overflow: hidden;",
    )

    body = el(
        "body",
        preheader_span,
        outer,
        style="margin: 0; padding: 0; background-color: #0B0F19; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #F1F5F9;",
    )

    return document(el("html", head, body, lang="en"))


async def send_resend_email(
    *,
    to_email: str,
    subject: str,
    html: str,
    attachments: Optional[List[Dict[str, str]]] = None,
) -> bool:
    """Send an email using Resend API, with graceful fallback logging."""
    if not settings.RESEND_API_KEY:
        logger.info(
            "RESEND_API_KEY not configured. Simulated email to %s: '%s' (attachments=%d)",
            to_email,
            subject,
            len(attachments or []),
        )
        return True

    payload: Dict[str, Any] = {
        "from": settings.RESEND_FROM_EMAIL,
        "to": [to_email],
        "subject": subject,
        "html": html,
    }
    if attachments:
        payload["attachments"] = attachments

    headers = {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(RESEND_ENDPOINT, json=payload, headers=headers)
        if response.status_code in {200, 201}:
            logger.info("Resend email sent successfully to %s: %s", to_email, subject)
            return True
        logger.warning(
            "Resend returned %d for email to %s: %s",
            response.status_code,
            to_email,
            response.text[:200],
        )
        return False
    except Exception as exc:
        logger.error("Failed to deliver Resend email to %s: %s", to_email, exc)
        return False


# --------------------------------------------------------------------------
# Branded Notification Templates
# --------------------------------------------------------------------------

async def send_welcome_email(user_email: str, user_name: str) -> bool:
    name = (user_name or "Intern").strip()
    content: List[Node] = [
        el(
            "p",
            "Your Turnpike Analyst account has been successfully created. You now have full access to our"
            " project catalogue, internship programme, automated code reviewer, and verified certification platform.",
        ),
        el(
            "div",
            el("p", "Next steps to earn your verified credential:", style="margin: 0 0 8px 0; font-size: 13px; font-weight: 600; color: #38BDF8;"),
            el(
                "ul",
                el("li", "Browse published internship project briefs or propose your own architecture."),
                el("li", "Enrol to start your build clock and receive requirements."),
                el("li", "Connect your GitHub repository, submit your .zip code archive, and answer AI follow-up questions."),
                style="margin: 0; padding-left: 20px; font-size: 13px; color: #CBD5E1; line-height: 1.6;",
            ),
            style=_CARD_PANEL,
        ),
        el("p", "We are excited to see what you build."),
    ]
    html = _base_email_template(
        preheader="Welcome to Turnpike Analyst — your account is ready.",
        headline=f"Welcome aboard, {name}!",
        content=content,
        action_text="Explore Projects & Dashboard",
        action_url=f"{settings.SITE_PUBLIC_URL.rstrip('/')}/internship",
    )
    return await send_resend_email(
        to_email=user_email,
        subject="Welcome to Turnpike Analyst — Your Account is Ready",
        html=html,
    )


async def send_verification_code_email(user_email: str, code: str, user_name: str = "") -> bool:
    """One-time 6-digit code for email-verified manual sign-up."""
    name = (user_name or "").strip()
    greeting = f"Hi {name}," if name else "Hi there,"
    content: List[Node] = [
        el("p", greeting),
        el(
            "p",
            "Use the verification code below to confirm your email and finish creating your"
            " Turnpike Analyst account. The code expires in 10 minutes.",
        ),
        el(
            "div",
            el(
                "span",
                code,
                style=(
                    "font-family: 'SF Mono', ui-monospace, 'Roboto Mono', Menlo, monospace;"
                    " font-size: 34px; font-weight: 700; letter-spacing: 0.4em; color: #F8FAFC;"
                    " padding-left: 0.4em;"
                ),
            ),
            style=(
                _CARD_PANEL
                + " text-align: center; padding: 26px 18px;"
            ),
        ),
        el(
            "p",
            "If you did not request this, you can safely ignore this email — no account will be created.",
            style="font-size: 12px; color: #94A3B8;",
        ),
    ]
    html = _base_email_template(
        preheader="Your Turnpike Analyst verification code.",
        headline="Verify your email",
        content=content,
        footer_note="This code is valid for 10 minutes and can be used once.",
    )
    return await send_resend_email(
        to_email=user_email,
        subject=f"{code} is your Turnpike Analyst verification code",
        html=html,
    )


async def send_application_received_email(
    user_email: str,
    user_name: str,
    project_title: str,
    duration_months: int,
    enrollment_id: str,
) -> bool:
    """Confirm enrollment/application without issuing Offer Letter or Certificate prior to admin approval."""
    name = (user_name or "Intern").strip()
    site_url = settings.SITE_PUBLIC_URL.rstrip("/")
    workspace_url = f"{site_url}/internship/dashboard/{enrollment_id}"
    duration_label = f"{duration_months} month" + ("s" if duration_months > 1 else "")
    content: List[Node] = [
        el("p", f"Dear {name},"),
        el(
            "p",
            "Thank you for registering your internship project ",
            el("strong", project_title),
            f" ({duration_label}) with ",
            el("strong", "Turnpike Analyst"),
            ".",
        ),
        el(
            "div",
            el("p", "Application & Review Status", style="margin: 0 0 8px 0; font-size: 12px; text-transform: uppercase; letter-spacing: 0.08em; color: #38BDF8; font-weight: 700;"),
            el(
                "p",
                "Your project workspace is active so you can build and submit your repository, demo walkthrough, and documentation. "
                "Your official QR-verified Internship Offer Letter and Completion Certificate will be issued and emailed automatically once an administrator reviews and approves your internship dates.",
                style="margin: 0; font-size: 13px; color: #CBD5E1; line-height: 1.6;",
            ),
            style=_CARD_PANEL,
        ),
    ]
    html = _base_email_template(
        preheader=f"Project '{project_title}' registered — pending admin approval.",
        headline="Internship Project Registered — Pending Admin Approval",
        content=content,
        action_text="Open My Internship Workspace",
        action_url=workspace_url,
    )
    return await send_resend_email(
        to_email=user_email,
        subject=f"Turnpike Analyst Internship Registered: {project_title} (Pending Approval)",
        html=html,
    )


async def send_enrollment_email(
    user_email: str,
    user_name: str,
    project_title: str,
    duration_months: int,
    deadline_at: datetime,
    enrollment_id: Optional[str] = None,
    enrolled_at: Optional[datetime] = None,
    college_name: Optional[str] = None,
    custom_consignment_no: Optional[str] = None,
    custom_issue_date: Optional[datetime] = None,
    technologies: str = "",
) -> bool:
    name = (user_name or "Intern").strip()

    start_dt = enrolled_at or datetime.now(timezone.utc)
    if isinstance(start_dt, str):
        try:
            start_dt = datetime.fromisoformat(start_dt.replace("Z", "+00:00"))
        except ValueError:
            start_dt = datetime.now(timezone.utc)

    end_dt = deadline_at
    if isinstance(end_dt, str):
        try:
            end_dt = datetime.fromisoformat(end_dt.replace("Z", "+00:00"))
        except ValueError:
            end_dt = datetime.now(timezone.utc)

    issue_dt = custom_issue_date or start_dt
    if isinstance(issue_dt, str):
        try:
            issue_dt = datetime.fromisoformat(issue_dt.replace("Z", "+00:00"))
        except ValueError:
            issue_dt = start_dt

    start_str = start_dt.strftime("%d %B %Y")
    end_str = end_dt.strftime("%d %B %Y")
    issue_str = issue_dt.strftime("%d %B %Y")
    duration_label = f"{duration_months} month" + ("s" if duration_months > 1 else "")

    site_url = settings.SITE_PUBLIC_URL.rstrip("/")
    workspace_url = (
        f"{site_url}/internship/dashboard/{enrollment_id}"
        if enrollment_id
        else f"{site_url}/internship/dashboard"
    )
    offer_letter_url = (
        f"https://turnpikeanalyst-backend.onrender.com/api/v1/internship/enrollments/{enrollment_id}/offer-letter?format=pdf"
        if enrollment_id
        else workspace_url
    )
    verify_offer_url = (
        f"{site_url}/verify/OL-{enrollment_id}"
        if enrollment_id
        else f"{site_url}/verify"
    )

    short_code = enrollment_id[-4:].upper() if enrollment_id and len(enrollment_id) >= 4 else "0875"
    consignment_no = custom_consignment_no or f"{short_code}/TPA{issue_dt.year}"

    attachments: List[Dict[str, str]] = []
    if enrollment_id:
        try:
            from app.services.certificate_render import render_offer_letter_certificate

            offer_pdf = render_offer_letter_certificate(
                recipient_name=name,
                project_title=project_title,
                consignment_no=consignment_no,
                issue_date=issue_str,
                start_date=start_str,
                end_date=end_str,
                duration_label=duration_label.title(),
                college_name=college_name or "Haldia Institute of Technology",
                technologies=technologies,
                certificate_number=f"OL-{enrollment_id}",
            )
            attachments.append(
                {
                    "filename": f"Turnpike-Offer-Letter-{short_code}.pdf",
                    "content": base64.b64encode(offer_pdf).decode("ascii"),
                }
            )
        except Exception as pdf_exc:
            logger.warning("Could not attach offer letter PDF for %s: %s", enrollment_id, pdf_exc)

    def row(label: str, value: str, value_style: str) -> Node:
        return el(
            "tr",
            el("td", label, style="color: #94A3B8; padding: 5px 0; width: 150px;"),
            el("td", value, style=value_style),
        )

    content: List[Node] = [
        el("p", f"Dear {name},"),
        el(
            "p",
            "We are pleased to confirm your selection and enrollment for ",
            el("strong", project_title),
            " under the ",
            el("strong", "Turnpike Analyst Long Term Internship Programme"),
            f" for the period ",
            el("strong", f"{start_str} to {end_str}"),
            f" ({duration_label}). Your official ",
            el("strong", "Internship Offer Letter (PDF)"),
            " carrying our scannable QR verification seal is attached directly to this email.",
        ),
        el(
            "div",
            el(
                "table",
                row("Intern Name:", name, "color: #F8FAFC; font-weight: 600; padding: 5px 0;"),
                row("Project / Role:", project_title, "color: #F8FAFC; font-weight: 600; padding: 5px 0;"),
                row("Consignment No:", consignment_no, "color: #38BDF8; font-family: monospace; font-weight: 700; padding: 5px 0;"),
                row("Start Date:", start_str, "color: #F8FAFC; font-weight: 600; padding: 5px 0;"),
                row("End Date:", end_str, "color: #F8FAFC; font-weight: 600; padding: 5px 0;"),
                row("Duration:", duration_label.title(), "color: #F8FAFC; padding: 5px 0;"),
                row("Issue Date:", issue_str, "color: #94A3B8; padding: 5px 0;"),
                row("Verification:", "Official & QR Verified", "color: #10B981; font-weight: 700; padding: 5px 0;"),
                role="presentation",
                border="0",
                cellpadding="0",
                cellspacing="0",
                width="100%",
                style="font-size: 13px;",
            ),
            style=_CARD_PANEL,
        ),
        el(
            "div",
            el(
                "a",
                "📄 Download Offer Letter (PDF)",
                href=offer_letter_url,
                target="_blank",
                style=(
                    "display: inline-block; background: #059669; color: #ffffff; padding: 11px 20px; "
                    "border-radius: 10px; font-weight: 600; text-decoration: none; font-size: 13px; margin: 4px;"
                ),
            ),
            el(
                "a",
                "✓ Verify Offer Letter Online",
                href=verify_offer_url,
                target="_blank",
                style=(
                    "display: inline-block; background: #1E293B; color: #E2E8F0; border: 1px solid #334155; "
                    "padding: 11px 20px; border-radius: 10px; font-weight: 600; text-decoration: none; font-size: 13px; margin: 4px;"
                ),
            ),
            style="margin: 18px 0; text-align: center;",
        ),
        el(
            "div",
            el("p", "College HOD & Department Verification Notice", style="margin: 0; font-size: 12px; text-transform: uppercase; letter-spacing: 0.08em; color: #38BDF8; font-weight: 700;"),
            el(
                "p",
                "College Heads of Department (HODs), faculty coordinators, and placement officers may verify this "
                "Internship Offer Letter in real time by scanning the QR code printed below the Turnpike Analyst logo "
                "on the attached PDF or by visiting ",
                el("a", verify_offer_url, href=verify_offer_url, style="color: #38BDF8; word-break: break-all;"),
                ". Issued by Turnpike Analyst LLC (Pennsylvania, USA) & Turnpike Analyst LLP (Kolkata, India · MCA LLP ID: ABZ-6948 · MSME & WB Trade Reg. No: 1318).",
                style="margin: 6px 0 0 0; font-size: 12px; color: #CBD5E1; line-height: 1.5;",
            ),
            style="background-color: rgba(56, 189, 248, 0.08); border: 1px solid rgba(56, 189, 248, 0.25); border-radius: 14px; padding: 16px; margin: 18px 0;",
        ),
    ]
    html = _base_email_template(
        preheader=f"Official Internship Offer Letter ({start_str} – {end_str}) issued for {name}.",
        headline="Official Internship Offer Letter",
        content=content,
        action_text="Open Intern Dashboard",
        action_url=workspace_url,
    )
    return await send_resend_email(
        to_email=user_email,
        subject=f"Official Internship Offer Letter: {name} | {project_title} ({consignment_no})",
        html=html,
        attachments=attachments or None,
    )


async def send_questions_ready_email(
    user_email: str,
    user_name: str,
    project_title: str,
    enrollment_id: str,
    question_count: int,
) -> bool:
    name = (user_name or "Intern").strip()
    content: List[Node] = [
        el("p", f"Hi {name},"),
        el(
            "p",
            "Our automated engineering review has completed analyzing your code across your GitHub"
            " repository/repositories, your source archive, and your live deployment for ",
            el("strong", project_title),
            ".",
        ),
        el(
            "p",
            "Based on your exact architecture and implementation, ",
            el("strong", f"{question_count} project-specific follow-up questions"),
            " have been generated.",
        ),
        el(
            "div",
            el("p", "Anti-Cheat & Authenticity Notice:", style="margin: 0; font-size: 13px; color: #10B981; font-weight: 600;"),
            el(
                "p",
                "Please answer these questions in your own words. Copy-pasting is disabled in the dashboard to"
                " ensure genuine technical reflections. Explain your real design choices and debugging trade-offs.",
                style="margin: 6px 0 0 0; font-size: 13px; color: #CBD5E1;",
            ),
            style="background-color: rgba(16, 185, 129, 0.08); border: 1px solid rgba(16, 185, 129, 0.25); border-radius: 14px; padding: 18px; margin: 20px 0;",
        ),
    ]
    html = _base_email_template(
        preheader="Automated review complete: follow-up technical questions are waiting.",
        headline="AI Code Review Complete — Questions Waiting",
        content=content,
        action_text="Answer Technical Questions",
        action_url=f"{settings.SITE_PUBLIC_URL.rstrip('/')}/internship/dashboard/{enrollment_id}",
    )
    return await send_resend_email(
        to_email=user_email,
        subject=f"Follow-Up Technical Questions Ready: {project_title}",
        html=html,
    )


async def send_certificate_email(
    user_email: str,
    user_name: str,
    project_title: str,
    certificate_number: str,
    pdf_url: str,
    enrollment_id: Optional[str] = None,
    consignment_no: Optional[str] = None,
    issued_at: Optional[datetime] = None,
    enrolled_at: Optional[datetime] = None,
    deadline_at: Optional[datetime] = None,
    duration_months: Optional[int] = None,
    college_name: Optional[str] = None,
    technologies: str = "",
    certificate_pdf_bytes: Optional[bytes] = None,
    include_offer_letter_pdf: bool = False,
) -> bool:
    name = (user_name or "Intern").strip()
    site_url = settings.SITE_PUBLIC_URL.rstrip("/")
    verification_url = f"{site_url}/verify/{certificate_number}"
    cert_download_url = (
        f"https://turnpikeanalyst-backend.onrender.com/api/v1/internship/certificates/{certificate_number}/download"
    )
    offer_letter_url = (
        f"https://turnpikeanalyst-backend.onrender.com/api/v1/internship/enrollments/{enrollment_id}/offer-letter?format=pdf"
        if enrollment_id
        else None
    )

    issue_dt = issued_at or datetime.now(timezone.utc)
    if isinstance(issue_dt, str):
        try:
            issue_dt = datetime.fromisoformat(issue_dt.replace("Z", "+00:00"))
        except ValueError:
            issue_dt = datetime.now(timezone.utc)
    issue_date_str = issue_dt.strftime("%d %B %Y")

    start_dt = enrolled_at or issue_dt
    if isinstance(start_dt, str):
        try:
            start_dt = datetime.fromisoformat(start_dt.replace("Z", "+00:00"))
        except ValueError:
            start_dt = issue_dt

    end_dt = deadline_at
    if isinstance(end_dt, str):
        try:
            end_dt = datetime.fromisoformat(end_dt.replace("Z", "+00:00"))
        except ValueError:
            end_dt = None

    start_str = start_dt.strftime("%d %B %Y")
    end_str = end_dt.strftime("%d %B %Y") if isinstance(end_dt, datetime) else None
    months = duration_months or (max(1, round((end_dt - start_dt).days / 30.0)) if isinstance(end_dt, datetime) else 1)
    duration_label = f"{months} Month" + ("s" if months > 1 else "")

    short_code = (
        certificate_number.split("-")[-1][:4]
        if "-" in certificate_number
        else (enrollment_id[-4:].upper() if enrollment_id else "0875")
    )
    cons_no = consignment_no or f"{short_code}/TPA{issue_dt.year}"

    attachments: List[Dict[str, str]] = []
    try:
        from app.services.certificate_render import render_completion_certificate_pdf

        cert_bytes = certificate_pdf_bytes
        if not cert_bytes:
            cert_bytes = render_completion_certificate_pdf(
                recipient_name=name,
                certificate_number=certificate_number,
                start_date=start_str,
                end_date=end_str,
                duration_label=duration_label,
                project_title=project_title,
            )
        attachments.append(
            {
                "filename": f"Turnpike-Certificate-{certificate_number}.pdf",
                "content": base64.b64encode(cert_bytes).decode("ascii"),
            }
        )
        if include_offer_letter_pdf and enrollment_id:
            from app.services.certificate_render import render_offer_letter_certificate

            offer_bytes = render_offer_letter_certificate(
                recipient_name=name,
                project_title=project_title,
                consignment_no=cons_no,
                issue_date=start_str,
                start_date=start_str,
                end_date=end_str,
                duration_label=duration_label,
                college_name=college_name or "Haldia Institute of Technology",
                technologies=technologies,
                certificate_number=f"OL-{enrollment_id}",
            )
            attachments.append(
                {
                    "filename": f"Turnpike-Offer-Letter-{short_code}.pdf",
                    "content": base64.b64encode(offer_bytes).decode("ascii"),
                }
            )
    except Exception as attach_exc:
        logger.warning("Could not prepare PDF attachments for %s: %s", certificate_number, attach_exc)

    def detail_row(label: str, value: str, value_style: str = "color: #F8FAFC; font-weight: 600; padding: 5px 0;") -> Node:
        return el(
            "tr",
            el("td", label, style="color: #94A3B8; padding: 5px 0; width: 155px;"),
            el("td", value, style=value_style),
        )

    download_buttons: List[Node] = [
        el(
            "a",
            "📜 Download Certificate PDF",
            href=cert_download_url,
            target="_blank",
            style=(
                "display: inline-block; background: #059669; color: #ffffff; padding: 11px 20px; "
                "border-radius: 10px; font-weight: 600; text-decoration: none; font-size: 13px; margin: 4px;"
            ),
        ),
        el(
            "a",
            "✓ Verify Certificate Online",
            href=verification_url,
            target="_blank",
            style=(
                "display: inline-block; background: #1E293B; color: #E2E8F0; border: 1px solid #334155; "
                "padding: 11px 20px; border-radius: 10px; font-weight: 600; text-decoration: none; font-size: 13px; margin: 4px;"
            ),
        ),
    ]
    if offer_letter_url:
        download_buttons.append(
            el(
                "a",
                "📄 Download Offer Letter PDF",
                href=offer_letter_url,
                target="_blank",
                style=(
                    "display: inline-block; background: #0284C7; color: #ffffff; padding: 11px 20px; "
                    "border-radius: 10px; font-weight: 600; text-decoration: none; font-size: 13px; margin: 4px;"
                ),
            )
        )

    detail_rows: List[Node] = [
        detail_row("Intern Name:", name),
        detail_row("Role / Track:", project_title),
        detail_row("Certificate ID:", certificate_number, "color: #10B981; font-family: monospace; font-weight: 700; padding: 5px 0;"),
        detail_row("Consignment No:", cons_no, "color: #38BDF8; font-family: monospace; font-weight: 700; padding: 5px 0;"),
        detail_row("Start Date:", start_str),
    ]
    if end_str:
        detail_rows.append(detail_row("End Date:", end_str))
    detail_rows.extend([
        detail_row("Duration:", duration_label),
        detail_row("Issued On:", issue_date_str),
        detail_row("Verification:", "Official & QR Verified", "color: #10B981; font-weight: 700; padding: 5px 0;"),
    ])

    period_clause = f" from {start_str} to {end_str} ({duration_label})" if end_str else f" ({duration_label})"

    content: List[Node] = [
        el("p", f"Dear {name},"),
        el(
            "p",
            "Congratulations! Your internship under the ",
            el("strong", "Turnpike Analyst Long Term Internship Programme"),
            " for ",
            el("strong", project_title),
            " (Role: ",
            el("strong", "Full Stack Developer"),
            f"){period_clause} has been officially reviewed and ",
            el("strong", "APPROVED"),
            ". "
            + (
                "Both your official QR-verified Internship Offer Letter PDF and your Internship Completion Certificate PDF are attached directly to this email."
                if include_offer_letter_pdf
                else "Your official QR-verified Internship Certificate PDF is attached directly to this email."
            ),
        ),
        el(
            "div",
            el("span", "Verified Credential & Approval Summary", style="font-size: 11px; text-transform: uppercase; letter-spacing: 0.15em; color: #F59E0B; font-weight: 700;"),
            el(
                "div",
                certificate_number,
                style="font-family: monospace; font-size: 20px; font-weight: 800; color: #F8FAFC; margin: 8px 0 6px 0; letter-spacing: 0.05em;",
            ),
            el(
                "p",
                (
                    f"Offer Letter ID: OL-{enrollment_id} · Permanently verifiable via QR code"
                    if include_offer_letter_pdf and enrollment_id
                    else "QR-verified & permanently registered in Turnpike Analyst's official public register."
                ),
                style="margin: 0; font-size: 12px; color: #94A3B8;",
            ),
            style="background: linear-gradient(135deg, rgba(217, 119, 6, 0.12) 0%, rgba(16, 185, 129, 0.08) 100%); border: 1px solid rgba(245, 158, 11, 0.35); border-radius: 16px; padding: 20px; margin: 20px 0; text-align: center;",
        ),
        el(
            "div",
            el(
                "table",
                *detail_rows,
                role="presentation",
                border="0",
                cellpadding="0",
                cellspacing="0",
                width="100%",
                style="font-size: 13px;",
            ),
            style=_CARD_PANEL,
        ),
        el(
            "div",
            *download_buttons,
            style="margin: 18px 0; text-align: center;",
        ),
        el(
            "div",
            el("p", "Full Issuing Organization Details — Turnpike Analyst", style="margin: 0 0 8px 0; font-size: 12px; text-transform: uppercase; letter-spacing: 0.08em; color: #38BDF8; font-weight: 700;"),
            el(
                "p",
                el("strong", "Turnpike Analyst LLC (Global Headquarter): "),
                "Hamilton Business Center – Suite 328, 1101 Hamilton St, Allentown, Pennsylvania 18101, USA.",
                style="margin: 0 0 6px 0; font-size: 12px; color: #CBD5E1; line-height: 1.5;",
            ),
            el(
                "p",
                el("strong", "Turnpike Analyst LLP (India Division Office): "),
                "Kolkata, West Bengal 700091, India · Ministry of Corporate Affairs (MCA) LLP ID: ABZ-6948 · MSME Govt. of India Registered Enterprise · Govt. of West Bengal Trade Registration No: 1318.",
                style="margin: 0 0 6px 0; font-size: 12px; color: #CBD5E1; line-height: 1.5;",
            ),
            el(
                "p",
                el("strong", "Official Signatories & Verification Desk: "),
                "Rajib Hossain (VP, Worldwide Sales & Marketing) & Mohammed Ekbaluddin (Client Partner) · ",
                el("a", "hr@turnpikeanalyst.com", href="mailto:hr@turnpikeanalyst.com", style="color: #38BDF8;"),
                " · ",
                el("a", "www.turnpikeanalyst.com", href="https://www.turnpikeanalyst.com", style="color: #38BDF8;"),
                " · Verify online anytime at ",
                el("a", verification_url, href=verification_url, style="color: #38BDF8; word-break: break-all;"),
                ".",
                style="margin: 0; font-size: 12px; color: #CBD5E1; line-height: 1.5;",
            ),
            style="background-color: rgba(56, 189, 248, 0.08); border: 1px solid rgba(56, 189, 248, 0.25); border-radius: 14px; padding: 16px; margin: 18px 0;",
        ),
    ]
    html = _base_email_template(
        preheader=(
            f"Approved! Your Turnpike Analyst Offer Letter & Certificate ({certificate_number}) are attached."
            if include_offer_letter_pdf
            else f"Congratulations {name}! Your Turnpike Analyst Internship Certificate ({certificate_number}) is attached."
        ),
        headline=(
            "Internship Approved — Official Offer Letter & Certificate Issued"
            if include_offer_letter_pdf
            else "Official Internship Certificate Issued"
        ),
        content=content,
        action_text="View & Verify Credential Online",
        action_url=verification_url,
    )
    return await send_resend_email(
        to_email=user_email,
        subject=(
            f"Approved Internship Offer Letter & Certificate: {name} | {project_title} ({certificate_number})"
            if include_offer_letter_pdf
            else f"Official Internship Certificate: {name} | {project_title} ({certificate_number})"
        ),
        html=html,
        attachments=attachments or None,
    )
