import json
import math
import base64
import os
import tempfile
from datetime import datetime as _dt
import uuid
import re
import requests
import secrets
from functools import wraps

from datetime import datetime, timedelta
from typing import List
from django.utils import timezone

from ninja import NinjaAPI, File
from ninja.files import UploadedFile
from ninja.security import django_auth

from django.middleware.csrf import get_token
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from allauth.account.models import EmailAddress
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.template import Template, Context
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, Count, Exists, F, IntegerField, Max, OuterRef, Prefetch, Q, Subquery, Sum, Value, When, prefetch_related_objects
from django.db.models.functions import Cast, Coalesce, Collate, Concat, Length, LPad, NullIf, Trim

from django.conf import settings
from django.http import FileResponse
from django.http.request import RawPostDataException
import logging

logger = logging.getLogger(__name__)

from main.models import (HANGUL, ApiKey, User, Event, EmailTemplate, EmailAttachment, EventInvitation, Attendee, RegistrationCategory, has_paid_for, registrations_by_email, lookup_registrations, with_payment_state, REGISTERED_Q, UNPAID_Q,
    attendee_addresses, contact_address,
    CustomQuestion, CustomAnswer, Abstract, AbstractVote, OnSiteAttendee, Institution, PaymentHistory, BusinessSettings, ExchangeRate, ManualTransaction, AccountSettings, PrivacyPolicy, TermsOfService, Organizer, SiteSettings, NicePayTransaction, PaymentSettings)
from main.schema import *
from main.utils import validate_abstract_file, sanitize_filename, rate_limit, sanitize_email_header, validate_email_format, validate_editor_file, generate_onsite_code, generate_order_id, render_email_template
from main import nicepay
from django.template import TemplateSyntaxError

from main import email_body
from main.middleware import holds_unstorable
from main import invitations
from main import backup as db_backup

from .tasks import send_mail, send_mail_with_attachment

class AtomicWritesAPI(NinjaAPI):
    """Every write endpoint is all or nothing.

    A POST view runs inside a transaction, so a request refused part-way -
    a missing field, input the database cannot hold, any error - leaves no
    half-made change behind: Ninja turns the exception into its response
    only after it has left the transaction and rolled it back. The emails
    such a view queues go out on commit (delay_on_commit), never for a
    change that was undone.
    """

    def post(self, path, atomic=True, **kwargs):
        register = super().post(path, **kwargs)

        def decorator(view_func):
            register(transaction.atomic(view_func) if atomic else view_func)
            return view_func
        return decorator


api = AtomicWritesAPI(csrf=True, auth=django_auth)


class MalformedJSON(ValueError):
    """Request input that does not parse as JSON."""


class MissingField(KeyError):
    """A view asked the request for a field it did not send."""


class RequestDict(dict):
    """A JSON object from the request: a missing field is the caller's
    omission (MissingField, a 400 naming it), not a server error. .get()
    and `in` behave as on any dict."""

    def __missing__(self, key):
        raise MissingField(key)


class UnstorableInput(ValueError):
    """Request input holding text PostgreSQL cannot store (see RejectNulMiddleware)."""


def _not_json(token):
    """NaN and Infinity, which Python's parser accepts but JSON has not."""
    raise ValueError(f'{token} is not JSON')


def _finite_float(text):
    """A JSON number too large for a float (1e400) would read as infinity."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f'{text} is out of range')
    return value


def whole_number(value):
    """`value` as an id if it is a whole number - an int, or digits as text -
    else None. Not 1.5 or true read as 1, the way int() would."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdecimal() and len(value.strip()) <= 19:
        return int(value)
    return None


def read_json(text):
    """JSON the caller sent - a request body, or a field holding JSON text.

    Every way such input can fail to parse - bad syntax, bytes that are not
    UTF-8, nesting too deep for the parser, a number past Python's digit
    limit - is the caller's mistake, raised as MalformedJSON and answered
    with a 400. Kept to request input on purpose: a payment gateway's reply
    that will not parse is a server error, and stays one.
    """
    try:
        data = json.loads(text, object_hook=RequestDict, parse_constant=_not_json, parse_float=_finite_float)
    except (ValueError, RecursionError) as exc:
        raise MalformedJSON(str(exc)) from exc
    # The middleware checks a body as sent; JSON decoded out of one of its
    # fields is checked here, as the view reads it.
    if holds_unstorable(data):
        raise UnstorableInput('NUL or an unpaired surrogate in the input')
    return data


def read_body(request):
    """The request body as the JSON object every view here expects.

    Valid JSON of another shape - a list, a number - is as unusable to a view
    reading fields from it, so it is refused the same way.
    """
    data = read_json(request.body)
    if not isinstance(data, dict):
        raise MalformedJSON('expected a JSON object')
    return data


@api.exception_handler(MalformedJSON)
def malformed_json(request, exc):
    return api.create_response(
        request, {"code": "invalid_json", "message": "The request body is not valid JSON."}, status=400)


@api.exception_handler(RawPostDataException)
def body_already_read(request, exc):
    """A JSON view sent a multipart upload too big to buffer: the body was
    streamed to the upload handlers and cannot be read as JSON."""
    return api.create_response(
        request, {"code": "invalid_json", "message": "The request body is not valid JSON."}, status=400)


@api.exception_handler(MissingField)
def missing_field(request, exc):
    return api.create_response(
        request, {"code": "missing_field", "message": f"Missing field: {exc.args[0]}"}, status=400)


@api.exception_handler(UnstorableInput)
def unstorable_input(request, exc):
    return api.create_response(
        request, {"code": "invalid_input", "message": "Invalid characters in the request."}, status=400)

def ensure_staff(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        request = args[0]
        user = request.user
        if not user.is_staff:
            return api.create_response(
                request,
                {"code": "permission_denied", "message": "Permission denied"},
                status=403,
            )
        return func(*args, **kwargs)
    return wrapper

def ensure_superuser(func):
    """Stricter than ensure_staff: for operations that can grant access.

    Issuing an API key binds it to an arbitrary account, so the ability to
    create one is the ability to act as that account — staff is not enough.
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        request = args[0]
        if not request.user.is_superuser:
            return api.create_response(
                request,
                {"code": "permission_denied", "message": "Superuser required"},
                status=403,
            )
        return func(*args, **kwargs)
    return wrapper

def ensure_event_staff(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        request = args[0]
        event_id = kwargs["event_id"]
        user = request.user
        if not (user.is_staff or Event.objects.filter(id=event_id, admins=user).exists()):
            return api.create_response(
                request,
                {"code": "permission_denied", "message": "Permission denied"},
                status=403,
            )
        # Staff pass for every event - including one that does not exist,
        # which every view here would then fail to load.
        if user.is_staff and not Event.objects.filter(id=event_id).exists():
            return api.create_response(
                request, {"code": "not_found", "message": "Event not found."}, status=404)
        return func(*args, **kwargs)
    return wrapper

MAX_PAGE_SIZE = 200
# Past any real list, and inside PostgreSQL's bigint OFFSET.
MAX_OFFSET = 2 ** 62


def page_bounds(offset, limit):
    """`offset` and `limit` as a page asks for them, held to what is sane."""
    return min(max(0, offset), MAX_OFFSET), max(1, min(limit, MAX_PAGE_SIZE))


def page_of(queryset, offset, limit, total=None, **extra):
    """One page of a list, with the total its pager needs.

    Every list endpoint answers in this shape - {items, total, offset, limit}
    and whatever else the caller adds (per-filter counts, say) - so the admin
    tables ask for the rows they show rather than for every row there is.
    A caller that already knows the total passes it, saving the count.
    """
    offset, limit = page_bounds(offset, limit)
    if total is None:
        total = queryset.count()
    return {'items': list(queryset[offset:offset + limit]), 'total': total,
            'offset': offset, 'limit': limit, **extra}


def full_name(first, middle, last):
    """'First Last' and 'First M Last' - a name as typed either way, the
    second as the tables show it when there is a middle initial."""
    with_initial = Concat(first, Case(When(**{middle: ''}, then=Value('')),
                                      default=Concat(Value(' '), middle)), Value(' '), last)
    return Concat(first, Value(' '), last), with_initial


def search_q(term, field, fields):
    """Rows whose `field` group contains `term`, case-insensitively.

    `fields` maps each searchable field the table offers to the columns it
    covers; 'all' (or a name the table does not offer) searches every one,
    as the client-side search it replaces did.
    """
    term = (term or '').strip()
    if not term:
        return Q()
    columns = fields.get(field) or [c for group in fields.values() for c in group]
    q = Q()
    for column in columns:
        q |= Q(**{f'{column}__icontains': term})
    return q


# Columns a table can be sorted by at once; more is never a real request.
MAX_SORT_KEYS = 5


# The database's own collation (glibc en_US) ignores a syllable's silent
# initial ㅇ, sorting 이 before 김; ICU's Korean one orders Hangul as a
# Korean reader does, then Latin letters, case aside - as the browser's
# Korean collator sorts the tables it holds.
SORT_COLLATION = 'ko-x-icu'


def text_sort(column):
    """A text column to sort by, in Korean order, with blank read as
    missing - so blanks go last whichever the direction, as the tables
    sorting in the browser put them. Trimmed, so a name built of empty
    parts is blank too."""
    return Collate(NullIf(Trim(F(column) if isinstance(column, str) else column), Value('')), SORT_COLLATION)


def text_sort_or(primary, fallback):
    """`primary`, or `fallback` where it is blank: what a table shows in
    Korean - the Korean name if there is one, the English otherwise."""
    return Coalesce(text_sort(primary), text_sort(fallback))


def ordered(queryset, order, sorts):
    """`queryset` sorted as a table's column headers ask.

    `order` is the sort the browser sends - column keys, comma-separated,
    the first deciding and each next one breaking its ties, a leading '-'
    for descending (`name,-email`). `sorts` maps the keys a table offers to
    the expressions behind them, or to a function returning them, for one
    that costs a query to build. Unknown keys are ignored. Missing values
    go last both ways; what still ties keeps the list's own order, and then
    its id, so pages never overlap.
    """
    terms, seen = [], set()
    for token in (order or '').split(',')[:MAX_SORT_KEYS]:
        token = token.strip()
        key = token.lstrip('-')
        if key in seen or key not in sorts:
            continue
        seen.add(key)
        expressions = sorts[key]() if callable(sorts[key]) else sorts[key]
        for expression in expressions:
            expression = F(expression) if isinstance(expression, str) else expression
            terms.append(expression.desc(nulls_last=True) if token.startswith('-')
                         else expression.asc(nulls_last=True))
    if not terms:
        return queryset
    return queryset.order_by(*terms, *queryset.query.order_by, 'pk')


@api.get("/me", response=UserSchema)
def get_user(request):
    # Clean up any verification keys for this user's email when they successfully authenticate
    from main.models import EmailVerificationKey
    EmailVerificationKey.objects.filter(email=request.user.email).delete()

    return request.user

@api.post("/me", response=UserSchema)
def update_user(request):
    data = read_body(request)
    # check if mandatory fields are filled (English name required for all)
    if not data["first_name"] or not data["last_name"] or not data["nationality"] or not data["institute"]:
        return api.create_response(
            request,
            {"errors": [{"message": "Required fields are not filled", "code": "invalid"}]},
            status=400,
        )

    # Korean nationals (nationality == 1) must also provide korean_name
    nationality = int(data["nationality"])
    if nationality == 1 and not data.get("korean_name", "").strip():
        return api.create_response(
            request,
            {"errors": [{"message": "Korean name is required for Korean nationals", "code": "invalid"}]},
            status=400,
        )

    user = request.user

    # Fix username to match email if mismatched (can happen with social signups)
    # Only allow setting username to the user's own verified email for security
    if user.username != user.email:
        user.username = user.email

    user.first_name = data["first_name"]
    user.last_name = data["last_name"]
    user.middle_initial = data.get("middle_initial", "")
    user.korean_name = data.get("korean_name", "")
    user.nationality = nationality
    user.job_title = data.get("job_title", "")
    user.department = data.get("department", "")

    # Assign institution by ID
    institute_id = data.get("institute")
    if institute_id:
        try:
            institution = Institution.objects.get(id=int(institute_id))
            user.institute = institution
        except (Institution.DoesNotExist, ValueError):
            return api.create_response(
                request,
                {"error": "Invalid institution"},
                status=400,
            )
    else:
        user.institute = None

    user.disability = data.get("disability", "")
    user.dietary = data.get("dietary", "")
    user.save()
    return user

@api.post("/me/delete")
def delete_user(request):
    data = read_body(request)
    password = data.get("password", "")

    user = request.user

    # Verify password
    if not user.check_password(password):
        return api.create_response(
            request,
            {"error": {"message": "Incorrect password", "code": "invalid_password"}},
            status=400,
        )

    # Delete the user account
    user.delete()

    return api.create_response(
        request,
        {"success": True, "message": "Account deleted successfully"},
        status=200,
    )

@api.get("/me/payment-history", response=List[PaymentHistorySchema])
def get_payment_history(request):
    """
    Get the payment history for the current user.
    Uses copied fields from PaymentHistory for data preservation.
    """
    user = request.user
    payments = PaymentHistory.objects.filter(attendee__user=user).select_related('event')

    payment_history = []
    # Dated where they were paid, as their receipts are.
    zone = business_zone()
    for payment in payments:
        payment_history.append({
            'number': payment.toss_order_id or str(payment.id),
            'checkout_date': payment.created_at.astimezone(zone).strftime('%Y-%m-%d'),
            'amount': payment.amount,
            'event_id': payment.event.id if payment.event else None,
            'event_name': payment.event_name,
            'start_date': payment.event_start_date.strftime('%Y-%m-%d') if payment.event_start_date else '',
            'end_date': payment.event_end_date.strftime('%Y-%m-%d') if payment.event_end_date else '',
            'venue': payment.event_venue,
            'venue_ko': payment.event_venue_ko,
            'organizers_en': payment.event_organizers_en,
            'organizers_ko': payment.event_organizers_ko,
            'status': payment.status,
            'payment_type': payment.payment_type,
            'provider': payment.provider,
            'attendee_name': payment.attendee_name,
            'attendee_name_ko': payment.attendee_korean_name,
            'attendee_institute': payment.attendee_institute,
            'attendee_institute_ko': payment.attendee_institute_ko,
        })

    return payment_history

@api.get("/me/payment/{order_id}", response=PaymentHistorySchema)
def get_payment_by_id(request, order_id: str):
    """
    Get a single payment by order ID for the current user.
    Uses copied fields from PaymentHistory for data preservation.
    """
    user = request.user
    # `number` below is the order id, or the row id when a payment has none -
    # so accept either here, or those receipts 404 no matter what is clicked.
    lookup = Q(toss_order_id=order_id)
    if order_id.isdigit():
        lookup |= Q(id=int(order_id))
    payment = (PaymentHistory.objects.select_related('event', 'manual_transaction')
               .filter(lookup, attendee__user=user).first())
    if payment is None:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Payment not found"},
            status=404,
        )
    return receipt_payload(payment)


@api.get("/receipt/{token}", response=PaymentHistorySchema, auth=None)
@rate_limit(max_requests=30, window_seconds=60)
def get_receipt_by_link(request, token: str):
    """A walk-in's receipt, by the link emailed to them: they have no account
    to see it through, so the secret in the link is what opens it. The same
    receipt a registrant sees, from the same copies of the payment."""
    payment = None
    if token:
        payment = (PaymentHistory.objects
                   .select_related('event', 'manual_transaction', 'attendee__user', 'onsite_attendee')
                   .filter(receipt_token=token).first())
    if payment is None:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Payment not found"},
            status=404,
        )
    receipt = receipt_payload(payment)
    # An admin of the event opening it from the payments or on-site tab may
    # send it from here; the walk-in opening their own link sees none of it.
    user = request.user
    if payment.event_id and user.is_authenticated and (
            user.is_staff or Event.objects.filter(id=payment.event_id, admins=user).exists()):
        receipt['payment_id'] = payment.id
        receipt['send_to'] = receipt_address(payment)
    return receipt


def business_zone():
    """The timezone the business keeps (BusinessSettings): dates on receipts
    and in the payment lists read in it, and times typed in its forms mean
    it - the server itself keeps UTC."""
    from zoneinfo import ZoneInfo
    return ZoneInfo(BusinessSettings.get_instance().timezone)


def parse_local_datetime(text, zone):
    """`YYYY-MM-DDTHH:MM[:SS]` as a form's datetime input sends it, read in
    `zone` unless it says otherwise; None when blank. ValueError if not a
    date and time at all."""
    text = (text or '').strip()
    if not text:
        return None
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    return value if value.tzinfo else value.replace(tzinfo=zone)


def is_desk_payment(payment):
    """A walk-in's payment entered by an admin - the record of money taken at
    the desk, which the admin may correct or delete outright."""
    return payment.provider == 'manual' and payment.is_desk


def receipt_payload(payment):
    """What a receipt shows, from the payment's own copies - so the amount is
    the one recorded, whatever the category charges."""
    # A payment entered by hand is recorded as '직접입력'; the receipt says
    # how it was actually paid - card, transfer or cash.
    manual = getattr(payment, 'manual_transaction', None) if payment.provider == 'manual' else None
    return {
        'number': payment.toss_order_id or str(payment.id),
        # The day it was paid where it was paid - in UTC a morning payment
        # in Korea is dated the day before.
        'checkout_date': payment.created_at.astimezone(business_zone()).strftime('%Y-%m-%d'),
        'amount': payment.amount,
        'event_id': payment.event.id if payment.event else None,
        'event_name': payment.event_name,
        'start_date': payment.event_start_date.strftime('%Y-%m-%d') if payment.event_start_date else '',
        'end_date': payment.event_end_date.strftime('%Y-%m-%d') if payment.event_end_date else '',
        'venue': payment.event_venue,
        'venue_ko': payment.event_venue_ko,
        'organizers_en': payment.event_organizers_en,
        'organizers_ko': payment.event_organizers_ko,
        'status': payment.status,
        'payment_type': manual.payment_type if manual else payment.payment_type,
        'provider': payment.provider,
        'attendee_name': payment.attendee_name,
        'attendee_name_ko': payment.attendee_korean_name,
        'attendee_institute': payment.attendee_institute,
        'attendee_institute_ko': payment.attendee_institute_ko,
    }

@api.get("/me/registration-history", response=List[RegistrationHistorySchema])
def get_registration_history(request):
    """
    Get the registration history for the current user.
    """
    user = request.user
    attendees = list(Attendee.objects.filter(user=user)
                     .select_related('event', 'user', 'category')
                     .prefetch_related('event__organizer_set', Prefetch('payments', to_attr='payment_list')))
    # The fee reads each event's speaker list; fetch them all at once.
    Event.prime_exempt_speaker_emails([a.event for a in attendees])

    registration_history = []
    for attendee in attendees:
        event = attendee.event

        # Construct attendee name
        name_parts = [attendee.first_name or '']
        if attendee.middle_initial:
            name_parts.append(attendee.middle_initial)
        name_parts.append(attendee.last_name or '')
        attendee_name = ' '.join(filter(None, name_parts))
        if attendee.korean_name:
            attendee_name = f"{attendee_name} ({attendee.korean_name})" if attendee_name else attendee.korean_name
        attendee_institute = attendee.institute or ''

        # Determine payment status. Priced from this attendee's category,
        # otherwise a student sees the wrong fee in their registration history.
        registration_fee = attendee.registration_fee
        if registration_fee == 0:
            payment_status = 'free'
        else:
            # Check if there's a completed payment for this attendee
            if any(p.status == 'completed' for p in attendee.payment_list):
                payment_status = 'completed'
            else:
                payment_status = 'pending'

        registration_history.append({
            'id': attendee.id,
            'registration_date': event.start_date.strftime('%Y-%m-%d'),  # Use event start date as fallback
            'event_id': event.id,
            'event_name': event.name,
            'start_date': event.start_date.strftime('%Y-%m-%d'),
            'end_date': event.end_date.strftime('%Y-%m-%d'),
            'venue': event.venue,
            'venue_ko': event.venue_ko,
            'organizers_en': event.organizers_en,
            'organizers_ko': event.organizers_ko,
            'attendee_name': attendee_name,
            'attendee_institute': attendee_institute,
            'registration_fee': registration_fee,
            'payment_status': payment_status,
            'is_attended': attendee.is_attended
        })

    # Sort by event start date descending
    registration_history.sort(key=lambda x: x['start_date'], reverse=True)

    return registration_history

@api.get("/csrftoken", auth=None)
def get_csrf_token(request):
    token = get_token(request)
    return {"csrftoken": token}

@api.get("/institutions", response=List[InstitutionSchema], auth=None)
def search_institutions(request, search: str = ""):
    from django.db.models import Q

    institutions = Institution.objects.all()

    if search:
        institutions = institutions.filter(
            Q(name_en__icontains=search) | Q(name_ko__icontains=search)
        )

    return list(institutions[:50])  # Limit to 50 results

@api.get("/institutions/{institution_id}", response=InstitutionSchema, auth=None)
def get_institution(request, institution_id: int):
    try:
        institution = Institution.objects.get(id=institution_id)
        return institution
    except Institution.DoesNotExist:
        return api.create_response(request, {"error": "Institution not found"}, status=404)

def korean_in_english_name(request, name_en):
    """A 400 when an institution's English name holds Korean, else None.

    Registrations copy both names when they are made, so an institution
    created with only its Korean name - typed into both fields on a Korean
    page - left every registration from it with no English name to export.
    """
    if HANGUL.search(name_en or ''):
        return api.create_response(
            request,
            {"code": "korean_in_english_name", "message": "The English name cannot contain Korean."},
            status=400,
        )
    return None


@api.post("/institutions", response=InstitutionSchema, auth=None)
@rate_limit(max_requests=10, window_seconds=60)
def create_institution(request, data: InstitutionCreateSchema):
    refused = korean_in_english_name(request, data.name_en)
    if refused:
        return refused

    # Check if institution already exists
    existing = Institution.objects.filter(name_en=data.name_en).first()
    if existing:
        return existing

    institution = Institution.objects.create(
        name_en=data.name_en,
        name_ko=data.name_ko
    )
    return institution

@api.get("/admin/institutions", response=InstitutionPageSchema)
@ensure_staff
def get_admin_institutions(request, offset: int = 0, limit: int = 50, search: str = "", field: str = "all",
                           order: str = ""):
    institutions = (Institution.objects.order_by('name_en', 'id')
                    .filter(search_q(search, field, {'name_en': ['name_en'], 'name_ko': ['name_ko']})))
    institutions = ordered(institutions, order, {
        'id': ['id'], 'name_en': [text_sort('name_en')], 'name_ko': [text_sort('name_ko')]})
    return page_of(institutions, offset, limit)

@api.get("/admin/institution/{institution_id}", response=InstitutionSchema)
@ensure_staff
def get_admin_institution(request, institution_id: int):

    try:
        institution = Institution.objects.get(id=institution_id)
        return institution
    except Institution.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Institution not found"},
            status=404,
        )

@api.post("/admin/institution/{institution_id}/update", response=InstitutionSchema)
@ensure_staff
def update_institution(request, institution_id: int, data: InstitutionCreateSchema):
    try:
        institution = Institution.objects.get(id=institution_id)
        # Ones already saved in Korean stay as they are; their Korean name
        # can still be edited without first finding an English one.
        if data.name_en != institution.name_en:
            refused = korean_in_english_name(request, data.name_en)
            if refused:
                return refused
        institution.name_en = data.name_en
        institution.name_ko = data.name_ko
        institution.save()
        return institution
    except Institution.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Institution not found"},
            status=404,
        )
    except IntegrityError:
        return api.create_response(
            request,
            {"code": "duplicate", "message": "An institution with this name already exists"},
            status=400,
        )

@api.post("/admin/institution/{institution_id}/delete", response=MessageSchema)
@ensure_staff
def delete_institution(request, institution_id: int):

    try:
        institution = Institution.objects.get(id=institution_id)
        institution.delete()
        return {"code": "success", "message": "Institution deleted successfully"}
    except Institution.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Institution not found"},
            status=404,
        )

EMAIL_TEMPLATE_FIELDS = ('email_template_registration', 'email_template_abstract_submission',
                         'email_template_certificate', 'email_template_invitation', 'email_template_receipt')


def with_active_categories(events):
    """Load each event's offered categories with the events, into the cache
    Event.active_categories reads, instead of one query per event."""
    return events.prefetch_related(Prefetch(
        'registration_categories',
        queryset=RegistrationCategory.objects.filter(is_active=True),
        to_attr='_active_categories'))


def admin_event_rows(events):
    """Events with everything EventAdminSchema reads, loaded up front."""
    return (with_active_categories(events)
            .select_related(*EMAIL_TEMPLATE_FIELDS)
            .prefetch_related('organizer_set',
                              *(f'{field}__attachments' for field in EMAIL_TEMPLATE_FIELDS)))


EVENT_SEARCH_FIELDS = {
    'name': ['name'],
    'venue': ['venue', 'venue_ko'],
    'id': ['id_text'],
}


@api.get("/admin/events", response=EventAdminPageSchema)
@ensure_staff
def get_admin_events(request, offset: int = 0, limit: int = 20, search: str = "", field: str = "all",
                     archived: bool = False, order: str = ""):
    """Every event, a page at a time, newest first. Archived ones only when
    asked for (`archived`), as the table's toggle shows them."""
    events = (Event.objects.annotate(id_text=Cast('id', CharField()))
              .filter(search_q(search, field, EVENT_SEARCH_FIELDS))
              .order_by('-start_date', '-id'))
    if not archived:
        events = events.filter(is_archived=False)
    events = ordered(events, order, {
        'id': ['id'], 'name': [text_sort('name')], 'venue': [text_sort('venue')],
        'venue_ko': [text_sort_or('venue_ko', 'venue')], 'archived': ['is_archived']})
    return page_of(admin_event_rows(events), offset, limit)

EVENT_CLOSING_SOON_DAYS = 7
FEATURED_LIMIT = 8
FEATURED_MINIMUM = 3


def public_events(request):
    """Every event this visitor may see in the public listing."""
    from django.db.models import Q

    events = Event.objects.filter(is_archived=False)
    if request.user.is_authenticated:
        if not request.user.is_superuser:
            events = events.filter(Q(published=True) | Q(admins=request.user))
    else:
        events = events.filter(published=True)
    return events.distinct()


@api.get("/events", response=PaginatedEventsSchema, auth=None)
def get_events(request, offset: int = 0, limit: int = 20, year: str = None, search: str = None,
               showOnlyOpen: bool = False, category: str = None, status: str = None):
    """The public listing, a page at a time, newest first.

    `category` narrows to one Event.CATEGORY_CHOICES key. `status` is what the
    listing's status chips filter on - `open` (registration still possible),
    `closing` (open, closing within EVENT_CLOSING_SOON_DAYS days) or `ended`
    (the event is over) - the same rules the cards colour themselves by.

    The first page also carries what the page around the list draws, all over
    every event the visitor may see, unfiltered: `featured`, the events still
    running or to come (up to FEATURED_LIMIT, soonest first) for the carousel,
    topped up with the most recently finished ones to FEATURED_MINIMUM so the
    carousel never runs nearly empty;
    `years`, every year with an event, for the year chips; and `counts`, events
    per category plus `total`.
    """
    from datetime import datetime, timedelta
    from django.db.models import Count, Q
    from django.db.models.functions import ExtractYear

    today = datetime.now().date()
    visible = public_events(request)
    events = visible

    if year and year != 'all':
        try:
            events = events.filter(start_date__year=int(year))
        except ValueError:
            events = events.none()

    if category and category != 'all':
        events = events.filter(category=category)

    if search:
        # organizers_en / organizers_ko are Event properties, not columns —
        # filtering on them raises FieldError. Organizers live in Organizer.
        events = events.filter(
            Q(name__icontains=search) |
            Q(venue__icontains=search) |
            Q(venue_ko__icontains=search) |
            Q(organizer_set__name__icontains=search) |
            Q(organizer_set__korean_name__icontains=search) |
            Q(organizer_set__affiliation__icontains=search) |
            Q(organizer_set__affiliation_ko__icontains=search)
        ).distinct()

    open_q = Q(registration_deadline__isnull=True) | Q(registration_deadline__gte=today)
    if showOnlyOpen or status == 'open':
        events = events.filter(open_q)
    if status == 'closing':
        # Strictly after today, as the cards count it: a deadline today is
        # still open but no longer "closing soon" - it closes tonight.
        events = events.filter(registration_deadline__gt=today,
                               registration_deadline__lte=today + timedelta(days=EVENT_CLOSING_SOON_DAYS))
    elif status == 'ended':
        events = events.filter(end_date__lt=today)

    # Sort, deduplicate, and get total count
    events = events.order_by('-start_date', '-id').distinct()
    total = events.count()

    # Apply pagination and prefetch what each row shows to prevent N+1 queries
    offset, limit = page_bounds(offset, limit)
    page = with_active_categories(events[offset:offset + limit].prefetch_related('organizer_set'))

    result = {
        "events": list(page),
        "total": total,
        "offset": offset,
        "limit": limit,
    }

    if offset == 0:
        # Visible ids first, so the aggregates below do not group over the
        # admins join that made `visible` distinct.
        ids = visible.values('id')
        base = Event.objects.filter(id__in=ids)
        featured = list(with_active_categories(
            base.filter(end_date__gte=today).order_by('start_date', 'id')
            .prefetch_related('organizer_set')[:FEATURED_LIMIT]))
        if len(featured) < FEATURED_MINIMUM:
            featured += with_active_categories(
                base.filter(end_date__lt=today).order_by('-end_date', '-id')
                .prefetch_related('organizer_set')[:FEATURED_MINIMUM - len(featured)])
        result["featured"] = featured
        result["years"] = sorted(
            {y for y in base.annotate(y=ExtractYear('start_date')).values_list('y', flat=True)},
            reverse=True)
        counts = {row['category']: row['n'] for row in
                  base.order_by().values('category').annotate(n=Count('id'))}
        counts['total'] = sum(counts.values())
        result["counts"] = counts

    return result

def _as_bool(v):
    """Accept a real JSON boolean or the legacy "true"/"false" strings."""
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


@api.post("/admin/event/add", response=MessageSchema)
@ensure_staff
def add_event(request):
    data = read_body(request)

    # Presence, not truthiness: capacity 0 means "no attendance limit" (the
    # registration check below only enforces capacity > 0), so `not capacity`
    # rejected exactly the value that expresses it. Missing keys are reported
    # rather than raising KeyError, which used to surface as a 500.
    missing = [f for f in ("name", "venue", "start_date", "end_date")
               if not str(data.get(f) or "").strip()]
    if data.get("capacity") is None or str(data.get("capacity")).strip() == "":
        missing.append("capacity")
    if missing:
        return api.create_response(
            request,
            {"code": "missing_fields",
             "message": f"Please fill all required fields: {', '.join(missing)}."},
            status=400,
        )

    # Parse organizers BEFORE creating anything. This used to run after the
    # Event row (and three EmailTemplates) were already written, so malformed
    # input raised a 500 and left a half-built event behind.
    organizers_data = data.get("organizers", []) or []
    if isinstance(organizers_data, str):
        try:
            organizers_data = read_json(organizers_data) if organizers_data.strip() else []
        except MalformedJSON:
            return api.create_response(
                request,
                {"code": "invalid_organizers",
                 "message": "organizers must be a list of objects "
                            "(name, korean_name, email, affiliation, affiliation_ko, order)."},
                status=400,
            )
    if not isinstance(organizers_data, list) or any(not isinstance(o, dict) for o in organizers_data):
        return api.create_response(
            request,
            {"code": "invalid_organizers",
             "message": "organizers must be a list of objects "
                        "(name, korean_name, email, affiliation, affiliation_ko, order)."},
            status=400,
        )

    # Categories likewise, before anything is written: a bad list used to be
    # found only after the event existed, and was then silently ignored.
    categories_data = data.get("registration_categories")
    try:
        if isinstance(categories_data, str):
            # Blank text is not sent at all, like an absent field.
            categories_data = read_json(categories_data) if categories_data.strip() else None
        categories_valid = categories_data is None or (
            isinstance(categories_data, list) and all(isinstance(c, dict) for c in categories_data))
    except MalformedJSON:
        categories_valid = False
    if not categories_valid:
        return api.create_response(
            request,
            {"code": "invalid_categories", "message": "registration_categories must be a list of categories."},
            status=400,
        )

    # Parse and validate main_languages
    main_languages_value = data.get("main_languages", [])
    if isinstance(main_languages_value, str):
        main_languages = read_json(main_languages_value) if main_languages_value else []
    else:
        main_languages = main_languages_value

    # Set default to English if not provided
    if not main_languages:
        main_languages = ['en']
    email_template_registration = EmailTemplate.objects.create(
        subject=settings.ACCOUNT_EMAIL_SUBJECT_PREFIX+"Registration Confirmation for {{ event.name }}",
        body="Dear {{ attendee.first_name }},\n\n"
            "Thank you for registering for {{ event.name }}! Your registration has been confirmed.\n\n"
            "Event Details:\n"
            " - Dates: {{ event.start_date|date:'F d, Y' }} - {{ event.end_date|date:'F d, Y' }}\n"
            " - Venue: {{ event.venue }}\n"
            " - Official Website: {{ event.link_info }}\n"
            " - Registration: " + settings.HEADLESS_URL_ROOT + "/event/{{ event.id }}/register\n"
            "{% if event.has_tiered_fees %} - Registration Category: {{ attendee.category_name }}\n{% endif %}"
            "\n"
            "If you have any questions, please contact us at: " + settings.EMAIL_FROM + "\n\n"
            "We look forward to seeing you at the event!\n\n"
            "Warm regards,\n"
            "{{ event.organizers_en }}"
    )
    email_template_abstract_submission = EmailTemplate.objects.create(
        subject=settings.ACCOUNT_EMAIL_SUBJECT_PREFIX+"Abstract Submission Confirmation for {{ event.name }}",
        body="Dear {{ attendee.first_name }},\n\n"
            "Thank you for submitting your abstract for {{ event.name }}! Your submission has been confirmed.\n\n"
            "Abstract Details:\n"
            " - Title: {{ abstract.title }}\n"
            " - Presentation Type: {{ abstract.get_presentation_type_display }}\n\n"
            "If you need to make any changes to your submission, please contact us at: " + settings.EMAIL_FROM + "\n\n"
            "Thank you for your contribution to {{ event.name }}. We appreciate your participation.\n\n"
            "Warm regards,\n"
            "{{ event.organizers_en }}"
    )
    email_template_certificate = EmailTemplate.objects.create(
        subject=settings.ACCOUNT_EMAIL_SUBJECT_PREFIX+"Certificate of Attendance for {{ event.name }}",
        body="Dear {{ attendee.first_name }},\n\n"
            "Please find attached your certificate of attendance for {{ event.name }}.\n\n"
            "Thank you for your participation.\n\n"
            "Best regards,\n"
            "{{ event.organizers_en }}"
    )
    email_template_invitation = EmailTemplate.objects.create(
        subject=settings.ACCOUNT_EMAIL_SUBJECT_PREFIX+"Invitation to {{ event.name }}",
        body=default_invitation_body(),
    )

    # Use provided link_info or default to empty (will be set after event creation)
    link_info = data.get("link_info", "").strip()

        # Default registration_deadline to day before start_date if not provided
    registration_deadline = data.get("registration_deadline")
    if not registration_deadline:
        from datetime import timedelta
        start_date = datetime.strptime(data["start_date"], "%Y-%m-%d").date()
        registration_deadline = start_date - timedelta(days=1)

    event = Event.objects.create(
        name=data["name"],
        description=data.get("description", ""),
        category=data.get("category", "conference"),
        link_info=link_info if link_info else "temp",  # Temporary value
        start_date=data["start_date"],
        end_date=data["end_date"],
        venue=data["venue"],
        venue_ko=data.get("venue_ko", ""),
        venue_address=data.get("venue_address", ""),
        venue_address_ko=data.get("venue_address_ko", ""),
        venue_latitude=float(data["venue_latitude"]) if data.get("venue_latitude") else None,
        venue_longitude=float(data["venue_longitude"]) if data.get("venue_longitude") else None,
        main_languages=main_languages,
        registration_deadline=registration_deadline,
        capacity=int(data["capacity"]),
        accepts_abstract=_as_bool(data.get("accepts_abstract")),
        abstract_submission_type=data.get("abstract_submission_type", "internal"),
        external_abstract_url=data.get("external_abstract_url", ""),
        email_template_registration=email_template_registration,
        email_template_abstract_submission=email_template_abstract_submission,
        email_template_certificate=email_template_certificate,
        email_template_invitation=email_template_invitation,
        onsite_code=generate_onsite_code(),
        created_by=request.user,
    )
    # The creator manages the event from the start, and stays on its admin list.
    event.admins.add(request.user)

    # Every event starts from the standard three categories; the form may send
    # its own set, which replaces them.
    event.seed_default_categories()
    # Sent at all - an empty list included, as JSON or as text, which makes
    # the event free - rather than non-empty once decoded.
    if categories_data is not None:
        error_message = replace_registration_categories(event, categories_data)
        if error_message:
            # Everything above is undone with the request's transaction.
            transaction.set_rollback(True)
            return api.create_response(
                request, {"code": "invalid_categories", "message": error_message}, status=400)

    # Add organizers (already validated above)
    for org in organizers_data:
        Organizer.objects.create(
            event=event,
            name=org.get("name", ""),
            korean_name=org.get("korean_name", ""),
            email=org.get("email", ""),
            affiliation=org.get("affiliation", ""),
            affiliation_ko=org.get("affiliation_ko", ""),
            order=org.get("order", 0),
        )

    # Set default link_info if not provided
    if not link_info:
        event.link_info = f"{settings.HEADLESS_URL_ROOT}/event/{event.id}"
        event.save()

    if _as_bool(data.get("accepts_abstract")) and data.get("abstract_submission_type", "internal") == "internal":
        event.abstract_deadline = data.get("abstract_deadline") or None
        event.capacity_abstract = int(data.get("capacity_abstract") or 0)
        event.max_votes = int(data.get("max_votes") or 0)
        event.save()

    return {"code": "success", "message": "Event added."}

def _fee_or(value, default):
    """Parse a price. Blank means "not set", which is `default`, not an error."""
    if value in (None, ""):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def replace_registration_categories(event, payload):
    """Apply the organiser's full category list to an event.

    The form sends every category it wants the event to have, in display order,
    so one call covers renames, repricing, reordering, additions and removals.
    Entries carrying an `id` update that category; the rest are new.

    A category left out of the list is removed - but only really deleted when
    nobody registered under it. Anyone already registered is priced by their
    category, so dropping the row would change what they owe; those are
    deactivated instead, which takes them off the form without touching anyone's
    registration.

    Returns an error message, or None when applied.
    """
    if isinstance(payload, str):
        try:
            payload = read_json(payload)
        except MalformedJSON:
            return "registration_categories must be a list of categories."
    if not isinstance(payload, list) or any(not isinstance(c, dict) for c in payload):
        return "registration_categories must be a list of categories."

    # An empty list is meaningful: an event with no categories charges nothing.
    named = [c for c in payload if str(c.get("name") or "").strip()]

    existing = {c.id: c for c in event.registration_categories.all()}
    kept = set()
    for order, item in enumerate(named):
        category = existing.get(item.get("id"))
        if category is None:
            category = RegistrationCategory(event=event)
        category.name = str(item["name"]).strip()[:200]
        category.name_ko = str(item.get("name_ko") or "").strip()[:200]
        category.fee = _fee_or(item.get("fee"), 0)
        category.onsite_fee = _fee_or(item.get("onsite_fee"), None)
        category.order = order
        category.is_active = True
        category.save()
        kept.add(category.id)

    for category in existing.values():
        if category.id in kept:
            continue
        if category.attendees.exists() or category.onsite_attendees.exists():
            if category.is_active:
                category.is_active = False
                category.save(update_fields=["is_active"])
        else:
            category.delete()

    if hasattr(event, "_active_categories"):
        del event._active_categories
    return None


@api.get("/event/{event_id}", response=EventSchema, auth=None)
def get_event(request, event_id: int):
    try:
        event = Event.objects.get(id=event_id)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )

    if event_hidden_from(request.user, event):
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )

    return event


def event_hidden_from(user, event):
    """True when this user may not see the event's public pages.

    Archived events are shown to global admins only, and drafts to event admins.
    """
    if event.is_archived:
        if not user.is_authenticated or not (user.is_superuser or user.is_staff):
            return True
    if not event.published:
        if not user.is_authenticated:
            return True
        is_admin = user.is_superuser or user.is_staff or event.admins.filter(id=user.id).exists()
        if not is_admin:
            return True
    return False

@api.get("/admin/event/{event_id}", response=EventAdminSchema)
@ensure_event_staff
def get_admin_event(request, event_id: int):
    try:
        event = admin_event_rows(Event.objects.filter(id=event_id)).get()
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {},
            status=404,
        )
    return event

@api.post("/event/{event_id}/update", response=MessageSchema)
@ensure_event_staff
def update_event(request, event_id: int):
    """Partial update: only the keys present in the body are touched.

    This used to read data["name"], data["start_date"], data["capacity"] etc.
    unconditionally — so any caller sending a subset got a KeyError 500 — and
    defaulted every absent optional field ("" / None / ['en']), silently wiping
    values the caller never mentioned. Clients that send the whole object are
    unaffected; clients that send a subset now behave as expected.
    """
    data = read_body(request)
    event = Event.objects.get(id=event_id)

    as_bool = _as_bool

    for field in ("name", "description", "category", "start_date", "end_date",
                  "venue", "venue_ko", "venue_address", "venue_address_ko",
                  "abstract_submission_type", "external_abstract_url"):
        if field in data:
            setattr(event, field, data[field])

    if "link_info" in data:
        link_info = (data.get("link_info") or "").strip()
        event.link_info = link_info if link_info else f"{settings.HEADLESS_URL_ROOT}/event/{event.id}"

    for field in ("venue_latitude", "venue_longitude"):
        if field in data:
            setattr(event, field, float(data[field]) if data[field] not in (None, "") else None)

    if "main_languages" in data:
        value = data["main_languages"]
        if isinstance(value, str):
            value = read_json(value) if value else []
        event.main_languages = value if value else ['en']

    if "registration_deadline" in data:
        if data["registration_deadline"]:
            event.registration_deadline = data["registration_deadline"]
        else:
            from datetime import timedelta
            start = event.start_date
            if isinstance(start, str):
                start = datetime.strptime(start, "%Y-%m-%d").date()
            event.registration_deadline = start - timedelta(days=1)

    if "capacity" in data:
        event.capacity = data["capacity"]
    # Prices live on the event's registration categories, which the form sends
    # as a whole list so adds, edits, reorders and removals arrive together.
    # As add_event reads them: blank text, or JSON null, is not sent at all.
    categories_sent = data.get("registration_categories")
    if isinstance(categories_sent, str):
        try:
            categories_sent = read_json(categories_sent) if categories_sent.strip() else None
        except MalformedJSON:
            return api.create_response(
                request, {"code": "invalid_categories",
                          "message": "registration_categories must be a list of categories."}, status=400)
    if categories_sent is not None:
        error_message = replace_registration_categories(event, categories_sent)
        if error_message:
            return api.create_response(
                request, {"code": "invalid_categories", "message": error_message}, status=400)
    if "accepts_abstract" in data:
        event.accepts_abstract = as_bool(data["accepts_abstract"])
    if "published" in data:
        event.published = as_bool(data["published"])
    if "invitation_code" in data:
        event.invitation_code = (data.get("invitation_code") or "").strip().upper()

    event.save()

    if event.accepts_abstract and event.abstract_submission_type == "internal":
        if "abstract_deadline" in data:
            event.abstract_deadline = data["abstract_deadline"] or None
        if "capacity_abstract" in data:
            event.capacity_abstract = int(data["capacity_abstract"]) if data["capacity_abstract"] not in (None, "") else 0
        if "max_votes" in data:
            event.max_votes = int(data["max_votes"]) if data["max_votes"] not in (None, "") else 2
        event.save()

    return {"code": "success", "message": "Event updated."}

@api.post("/event/{event_id}/toggle_published", response=MessageSchema)
@ensure_event_staff
def toggle_published(request, event_id: int):
    event = Event.objects.get(id=event_id)
    event.published = not event.published
    event.save()
    return {"code": "success", "message": "Event published status updated."}

@api.post("/admin/event/{event_id}/archive", response=MessageSchema)
@ensure_staff
def archive_event(request, event_id: int):
    try:
        event = Event.objects.get(id=event_id)
        event.is_archived = not event.is_archived
        event.save()
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )
    return {"code": "success", "message": "Event archived." if event.is_archived else "Event unarchived."}

@api.post("/event/{event_id}/nametag_settings", response=MessageSchema)
@ensure_event_staff
def update_nametag_settings(request, event_id: int):
    """Update nametag paper size and orientation settings for an event"""
    data = read_body(request)
    try:
        event = Event.objects.get(id=event_id)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )

    if "nametag_paper_width" in data:
        event.nametag_paper_width = float(data["nametag_paper_width"])
    if "nametag_paper_height" in data:
        event.nametag_paper_height = float(data["nametag_paper_height"])
    if "nametag_orientation" in data:
        event.nametag_orientation = data["nametag_orientation"]

    event.save()
    return {"code": "success", "message": "Nametag settings updated."}

def clean_attachment_paths(raw):
    """The media-relative paths of an attachment list posted by the admin UI.

    Entries arrive as the /media/ URLs the upload endpoint handed back. Anything
    that does not resolve to a file inside the media root is dropped rather than
    trusted - the list is client-supplied, and an attachment is read off disk.
    """
    paths = []
    for entry in raw or []:
        url = entry.get("url") if isinstance(entry, dict) else entry
        path = email_body.media_path(url)
        if path and path not in paths and default_storage.exists(path):
            paths.append(path)
    return paths


def default_invitation_body():
    """Starting text for the invitation email; the admin edits it per event.

    The link is a markdown link rather than a bare URL so it is clickable in
    the HTML part of the email whatever the recipient's client does with bare
    URLs. Rendered per recipient, since each gets their own token.
    """
    return (
        "Dear Colleague,\n\n"
        "It is our great pleasure to invite you to {{ event.name }}.\n\n"
        # The role sentence appears only for a speaker or chair; a plain
        # participant invitation goes straight to the details.
        "{% if invitation.as_speaker and invitation.as_chair %}"
        "We would be honoured if you would join us as an invited speaker and "
        "also serve as a session chair.\n\n"
        "{% elif invitation.as_speaker %}"
        "We would be honoured if you would join us as an invited speaker.\n\n"
        "{% elif invitation.as_chair %}"
        "We would be honoured if you would serve as a session chair.\n\n"
        "{% endif %}"
        "Event Details:\n"
        " - Dates: {{ event.start_date|date:'F d, Y' }} - {{ event.end_date|date:'F d, Y' }}\n"
        " - Venue: {{ event.venue }}\n"
        " - Official Website: {{ event.link_info }}\n\n"
        "To accept this invitation, kindly follow the link below. Should you not "
        "yet have an account, you may create one there; your registration for "
        "the event will be completed at the same time.\n\n"
        "[{{ invitation_link }}]({{ invitation_link }})\n\n"
        "{% if invitation.fee_waived %}Please note that the registration fee is "
        "waived for you.\n\n{% endif %}"
        "Should you have any questions, please do not hesitate to contact us at "
        + settings.EMAIL_FROM + ".\n\n"
        "We sincerely hope you will be able to join us and look forward to "
        "welcoming you.\n\n"
        # Sent in the committee's name, not the main admin's.
        "Yours sincerely,\n"
        "The Organising Committee\n"
        "{{ event.name }}"
    )


def ensure_invitation_template(event):
    """Events predating invitations have no template row; make one on demand."""
    if event.email_template_invitation is None:
        event.email_template_invitation = EmailTemplate.objects.create(
            subject=settings.ACCOUNT_EMAIL_SUBJECT_PREFIX + "Invitation to {{ event.name }}",
            body=default_invitation_body(),
        )
        event.save(update_fields=['email_template_invitation'])
    return event.email_template_invitation


def default_receipt_body():
    """Starting text for the email that sends a payment's receipt - to a
    walk-in when their desk payment is recorded, and to anyone an admin
    sends a receipt to; edited per event. It hands over the receipt; it does
    not confirm the payment, which the payer already knows about.
    `{{ amount }}` is the amount recorded for the payment - not the
    category's fee, which a payment may not match. `{{ name }}` is the
    Korean name where there is one, `{{ name_en }}` the English."""
    return (
        "{{ name }}님, {{ event.name }} 등록비 결제 영수증을 송부드립니다.\n\n"
        "- 결제 금액: {{ amount }}원\n"
        "- 결제일: {{ payment_date }}\n\n"
        "아래 링크에서 영수증을 확인 및 출력하실 수 있습니다.\n\n"
        "[영수증 보기]({{ receipt_link }})\n\n"
        "---\n\n"
        "Dear {{ name_en }},\n\n"
        "Please find below the receipt for your registration payment for {{ event.name }}.\n\n"
        "- Amount paid: KRW {{ amount }}\n"
        "- Date: {{ payment_date }}\n\n"
        "You can view and print it at the link below.\n\n"
        "[View your receipt]({{ receipt_link }})\n\n"
        "{{ event.name }}"
    )


def ensure_receipt_template(event):
    """The receipt email's template, made on first use."""
    if event.email_template_receipt is None:
        event.email_template_receipt = EmailTemplate.objects.create(
            subject=settings.ACCOUNT_EMAIL_SUBJECT_PREFIX + "[{{ event.name }}] 결제 영수증 / Payment receipt",
            body=default_receipt_body(),
        )
        event.save(update_fields=['email_template_receipt'])
    return event.email_template_receipt


def receipt_address(payment):
    """Where a payment's receipt goes: the payer's address as it is now -
    corrected since, perhaps - or, their record gone, the one copied when
    they paid."""
    current = ''
    if payment.onsite_attendee_id:
        current = payment.onsite_attendee.email
    elif payment.attendee_id:
        current = payment.attendee.email
    return current or payment.attendee_email


def receipt_link(payment):
    return f"{settings.HEADLESS_URL_ROOT}/receipt/t/{payment.receipt_token}"


def send_receipt_email(payment, event):
    """Queue a payment's receipt email; False when there is no address."""
    address = receipt_address(payment)
    if not address:
        return False
    template = ensure_receipt_template(event)
    context = {
        "event": event,
        "attendee": payment.onsite_attendee,
        # From the payment's copies, which outlive the payer's record: the
        # Korean name for the Korean text, the English for the English -
        # each falling back to the other where the payer gave only one.
        "name": payment.attendee_korean_name or payment.attendee_name,
        "name_en": payment.attendee_name,
        "amount": f"{payment.amount:,}",
        "payment_date": payment.created_at.astimezone(business_zone()).strftime('%Y-%m-%d'),
        "receipt_link": receipt_link(payment),
    }
    send_mail.delay_on_commit(
        render_email_template(template.subject, context),
        render_email_template(template.body, context),
        address,
        reply_to=event.main_admin.email if event.main_admin else None,
        rich=True,
        attachments=template_attachment_paths(template),
    )
    return True


def template_attachment_paths(template):
    """The files to attach to every send of this template."""
    if template is None:
        return []
    return list(template.attachments.values_list('file_path', flat=True))


def sync_template_attachments(template, raw):
    """Make the template's attachments match the posted list.

    Omitting the key entirely leaves them alone, so a client that knows nothing
    about attachments cannot wipe them by saving a subject.
    """
    if template is None or raw is None:
        return
    keep = clean_attachment_paths(raw)
    template.attachments.exclude(file_path__in=keep).delete()
    existing = set(template.attachments.values_list('file_path', flat=True))
    for path in keep:
        if path in existing:
            continue
        EmailAttachment.objects.create(
            template=template,
            file_path=path,
            filename=os.path.basename(path),
            size=default_storage.size(path),
        )


@api.post("/event/{event_id}/emailtemplates", response=MessageSchema)
@ensure_event_staff
def update_event_emailtemplates(request, event_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)
    event.email_template_registration.subject = data["email_template_registration_subject"]
    event.email_template_registration.body = data["email_template_registration_body"]
    event.email_template_registration.save()
    sync_template_attachments(
        event.email_template_registration, data.get("email_template_registration_attachments"))
    event.email_template_abstract_submission.subject = data["email_template_abstract_submission_subject"]
    event.email_template_abstract_submission.body = data["email_template_abstract_submission_body"]
    event.email_template_abstract_submission.save()
    sync_template_attachments(
        event.email_template_abstract_submission,
        data.get("email_template_abstract_submission_attachments"))
    # Handle certificate template (may not exist for older events)
    if event.email_template_certificate:
        event.email_template_certificate.subject = data["email_template_certificate_subject"]
        event.email_template_certificate.body = data["email_template_certificate_body"]
        event.email_template_certificate.save()
    else:
        # Create certificate template if it doesn't exist
        event.email_template_certificate = EmailTemplate.objects.create(
            subject=data["email_template_certificate_subject"],
            body=data["email_template_certificate_body"]
        )
        event.save()
    sync_template_attachments(
        event.email_template_certificate, data.get("email_template_certificate_attachments"))
    # Optional in the payload, so a client without the invitation section
    # cannot blank it out.
    if "email_template_invitation_subject" in data:
        invitation = ensure_invitation_template(event)
        invitation.subject = data["email_template_invitation_subject"]
        invitation.body = data.get("email_template_invitation_body", "")
        invitation.save()
        sync_template_attachments(invitation, data.get("email_template_invitation_attachments"))
    if "email_template_receipt_subject" in data:
        receipt = ensure_receipt_template(event)
        receipt.subject = data["email_template_receipt_subject"]
        receipt.body = data.get("email_template_receipt_body", "")
        receipt.save()
        sync_template_attachments(receipt, data.get("email_template_receipt_attachments"))
    return {"code": "success", "message": "Email templates updated."}

@api.get("/event/{event_id}/registered", response=RegistrationStatusSchema)
def check_registration_status(request, event_id: int):
    user = request.user
    event = Event.objects.get(id=event_id)
    attendee = event.attendees.filter(user__id=user.id).select_related('user', 'category').first()

    if not attendee:
        return {"registered": False, "payment_status": None}
    attendee.event = event
    abstract_submitted = attendee.abstracts.filter(event=event).exists()

    # Check payment status if event has a fee
    # A registration is considered paid if there's at least one completed payment
    payment_status = None
    if attendee.registration_fee > 0:
        payments = PaymentHistory.objects.filter(attendee=attendee)
        if payments.filter(status='completed').exists():
            payment_status = 'completed'
        else:
            # No completed payments - show as pending (even if there are cancelled payments)
            payment_status = 'pending'

    return {"registered": True, "payment_status": payment_status,
            "abstract_submitted": abstract_submitted}

@api.get("/event/{event_id}/questions", response=List[QuestionSchema])
def get_event_questions(request, event_id: int):
    event = Event.objects.filter(id=event_id).first()
    user = request.user
    # The registration form reads these, so they follow the event page's
    # visibility; the event's own admins see them whatever its state.
    is_admin = event is not None and (user.is_staff or event.admins.filter(id=user.id).exists())
    if event is None or (not is_admin and event_hidden_from(user, event)):
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )
    questions = event.custom_questions.all()
    return questions

@api.post("/event/{event_id}/questions", response=MessageSchema)
@ensure_event_staff
def update_event_questions(request, event_id: int):
    event = Event.objects.get(id=event_id)
    data = read_body(request)
    for q in event.custom_questions.all():
        if not any(q.id == q2.get("id") for q2 in data["questions"]):
            q.delete()
    for idx, q in enumerate(data["questions"]):
        if q.get("id") == -1:
            cq = CustomQuestion.objects.create(
                event=event,
                question=q["question"],
                order=idx
            )
        else:
            # Validate question belongs to this event to prevent cross-event modification
            cq = CustomQuestion.objects.get(id=q["id"], event=event)
            cq.question = q["question"]
            cq.order = idx
            cq.save()
            CustomAnswer.objects.filter(reference=cq).update(question=q["question"]["question"])
    return {"code": "success", "message": "Questions updated."}

@api.get("/event/{event_id}/stats", response=StatsSchema)
@ensure_event_staff
def get_event_stats(request, event_id: int):
    event = Event.objects.get(id=event_id)
    return {
        "registered": event.attendees.count(),
        "abstracts": event.abstracts.count(),
    }

def user_prefetches(prefix=''):
    """What UserSchema reads besides the row: linked accounts and addresses.

    Attached as plain lists (to_attr) rather than as prefetched managers:
    with ten thousand accounts, building a related manager and queryset per
    row cost more than the queries themselves. The schema reads the lists.
    """
    return [Prefetch(f'{prefix}socialaccount_set', to_attr='social_accounts'),
            Prefetch(f'{prefix}emailaddress_set', to_attr='email_addresses')]


def attendee_prefetches(prefix=''):
    """What AttendeeSchema reads besides the row, as plain lists (see above):
    payments, custom answers with their questions, and the account's."""
    return [Prefetch(f'{prefix}payments', to_attr='payment_list'),
            Prefetch(f'{prefix}custom_answers', to_attr='answer_list',
                     queryset=CustomAnswer.objects.select_related('reference')),
            *user_prefetches(f'{prefix}user__')]


def admin_attendee_rows(queryset):
    """Attendees with everything AttendeeSchema reads, loaded up front.

    The admin page reloads every list after each save, so a query per row
    made each save slower the larger the event: the account and its
    institute, linked social accounts, custom answers and their questions,
    and payments are all fetched here in a fixed number of queries - and
    whether each has submitted an abstract, in the same one as the rows.
    """
    return (queryset
            .select_related('category', 'user__institute')
            .annotate(has_abstract=Exists(Abstract.objects.filter(
                attendee=OuterRef('pk'), event=OuterRef('event_id'))))
            .prefetch_related(*attendee_prefetches()))


@api.get("/event/{event_id}/admin/user-lookup")
@ensure_event_staff
def lookup_user_for_registration(request, event_id: int, email: str = ""):
    """Who an exact address belongs to, so an admin registering someone by
    hand can see it is the right person first.

    Exact match only - no partial search - so an event admin cannot page
    through the site's accounts; this says no more than the registration it
    is about to create would show them anyway.
    """
    event = Event.objects.get(id=event_id)
    user = User.objects.filter(email__iexact=(email or "").strip()).select_related("institute").first()
    if user is None:
        return api.create_response(
            request, {"code": "no_account", "message": "No account uses that email address."}, status=404)
    return {
        "id": user.id,
        "name": f"{user.first_name} {user.last_name}".strip(),
        "korean_name": user.korean_name,
        "email": user.email,
        "institute": user.institute.name_en if user.institute else "",
        "institute_ko": user.institute.name_ko if user.institute else "",
        "already_registered": event.attendees.filter(user=user).exists(),
    }


@api.post("/event/{event_id}/admin/attendee/add", response=MessageSchema)
@ensure_event_staff
def register_user_for_event(request, event_id: int):
    """An event admin registers an existing account for the event, unpaid.

    For someone who signed up on the site but registered by phone or email.
    The registration is filled from their profile, as an accepted invitation
    is, in the category the admin chose and with no waiver - so in a paid
    category it waits on the unpaid tab until they log in and pay. The
    deadline does not apply (the admin is the override); capacity does, as
    the room does not get bigger.
    """
    event = Event.objects.get(id=event_id)
    data = read_body(request)

    def reject(code, message, status=400):
        return api.create_response(request, {"code": code, "message": message}, status=status)

    user = User.objects.filter(email__iexact=(data.get("email") or "").strip()).first()
    if user is None:
        return reject("no_account", "No account uses that email address.", status=404)
    if event.attendees.filter(user=user).exists():
        return reject("already_registered", "This person is already registered for the event.")
    if event.capacity > 0 and event.capacity <= event.attendees.count():
        return reject("event_full", "Sorry, the event is full.")
    # Any of this event's categories, retired ones included, as when an admin
    # changes someone's category; another event's would price this one.
    try:
        category = event.registration_categories.get(id=whole_number(data.get("category")))
    except RegistrationCategory.DoesNotExist:
        return reject("invalid_category", "Choose a registration category of this event.")

    attendee = invitations.attendee_from_profile(event, user, category)
    event.attendees.add(attendee)
    if data.get("send_confirmation"):
        invitations.send_registration_confirmation(event, attendee, user.email)
    logger.info("Admin %s registered user %s for event %s (attendee %s)",
                request.user.username, user.id, event.id, attendee.id)
    return {"code": "success", "message": "Registered."}


ATTENDEE_SEARCH_FIELDS = {
    'name': ['full_name', 'full_name_mi', 'korean_name'],
    'email': ['user__email', 'user_email'],
    'institute': ['institute', 'institute_ko', 'department'],
    'category': ['category__name', 'category__name_ko'],
    'job_title': ['job_title'],
    'id': ['nametag_text'],
}


def parse_ids(raw):
    """A comma-separated id list from the query string; junk is dropped."""
    # Longer than any bigint id cannot match - and int() refuses past 4300 digits.
    return [int(part) for part in (raw or '').split(',')
            if part.strip().isdecimal() and len(part.strip()) <= 19]


def filtered_attendees(event, status='all', search='', field='all', ids='', has_user=None,
                       has_abstract=None, has_completed_payment=None, not_speaker=False,
                       not_admin=False, attended=None, email=''):
    """The event's registrations narrowed the way the admin tables and pickers ask.

    `status` is the tab: 'registered' is the roster (free or paid), 'unpaid'
    those still owing money, 'all' both. The rest are the pickers' exclusions -
    registrants without an abstract yet, not already a speaker, and so on.
    """
    name, name_with_initial = full_name('first_name', 'middle_initial', 'last_name')
    attendees = with_payment_state(event.attendees.all(), event).annotate(
        full_name=name, full_name_mi=name_with_initial,
        nametag_text=Cast('attendee_nametag_id', CharField()),
    ).filter(search_q(search, field, ATTENDEE_SEARCH_FIELDS))
    if status == 'registered':
        attendees = attendees.filter(REGISTERED_Q)
    elif status == 'unpaid':
        attendees = attendees.filter(UNPAID_Q)
    if ids:
        attendees = attendees.filter(id__in=parse_ids(ids))
    if email.strip():
        # Exactly this address, read as Attendee.email reads it - the
        # speaker form's "has this person already paid?" check.
        wanted = email.strip().lower()
        attendees = attendees.filter(id__in=[pk for pk, account, kept in attendee_addresses(event)
                                             if contact_address(account, kept) == wanted])
    if has_user is not None:
        attendees = attendees.filter(user__isnull=not has_user)
    if has_abstract is not None:
        with_abstract = Abstract.objects.filter(attendee=OuterRef('pk'), event=event)
        attendees = attendees.filter(Exists(with_abstract) if has_abstract else ~Exists(with_abstract))
    if has_completed_payment is not None:
        attendees = attendees.filter(has_paid=has_completed_payment)
    if not_speaker:
        # Someone to list as a speaker: has an address, and it is not listed
        # yet - compared as Attendee.email and the speaker list read them.
        listed = {email.strip().lower() for email in event.speakers.values_list('email', flat=True)}
        attendees = attendees.exclude(id__in=[
            pk for pk, account, kept in attendee_addresses(event)
            if not contact_address(account, kept) or contact_address(account, kept) in listed])
    if not_admin:
        attendees = attendees.exclude(user__in=event.admins.all())
    if attended is not None:
        attendees = attendees.filter(is_attended=attended)
    # The unpaid tab lists the longest-waiting first; everything else by id.
    # Registrations from before the date was recorded have none, and have
    # waited longest of all, so they lead.
    if status == 'unpaid':
        return attendees.order_by(F('created_at').asc(nulls_first=True), 'id')
    return attendees.order_by('id')


def attendee_sorts(event):
    """What the registration tables (roster, unpaid) can be sorted by.

    A column showing the Korean name where there is one sorts by that under
    its `_ko` key, which the browser asks for on a Korean page.
    """
    name = full_name('first_name', 'middle_initial', 'last_name')[1]

    def role_rank():
        # By the first of their roles in display order - organizer, chair,
        # speaker, staff - then everyone else. The speaker list's roles are
        # matched in Python by address, as the column's own are.
        listed = event.speaker_roles
        chairs, speakers = [], []
        for pk, account, kept in attendee_addresses(event):
            held = listed.get(contact_address(account, kept), ())
            if 'chair' in held:
                chairs.append(pk)
            if 'speaker' in held:
                speakers.append(pk)
        return [Case(
            When(roles__contains=['organizer'], then=Value(0)),
            When(Q(roles__contains=['chair']) | Q(id__in=chairs), then=Value(1)),
            When(Q(roles__contains=['speaker']) | Q(id__in=speakers), then=Value(2)),
            When(roles__contains=['staff'], then=Value(3)),
            default=Value(4), output_field=IntegerField())]

    return {
        'id': ['attendee_nametag_id'],
        'attended': ['is_attended'],
        'role': role_rank,
        'name': [text_sort(name)],
        'name_ko': [text_sort_or('korean_name', name)],
        'category': [text_sort('category__name')],
        'category_ko': [text_sort_or('category__name_ko', 'category__name')],
        # What they are charged, as the fee column reads: nothing if free.
        'fee': [Case(When(is_free=True, then=Value(0)), default=F('category__fee'))],
        'abstract': ['has_abstract'],
        'email': [text_sort_or('user__email', 'user_email')],
        'nationality': ['nationality'],
        'institute': [text_sort('institute')],
        'institute_ko': [text_sort_or('institute_ko', 'institute')],
        'korean_name': [text_sort('korean_name')],
        'department': [text_sort('department')],
        'job_title': [text_sort('job_title')],
        'disability': [text_sort('disability')],
        'dietary': [text_sort('dietary')],
        'registered_at': ['created_at'],
    }


def attendee_rows_for(event, attendees):
    """Hand each row the event already loaded, for its fee exemption."""
    for attendee in attendees:
        attendee.event = event
    return attendees


@api.get("/event/{event_id}/attendees", response=AttendeePageSchema)
@ensure_event_staff
def get_event_attendees(request, event_id: int, status: str = 'registered', search: str = '',
                        field: str = 'all', offset: int = 0, limit: int = 10, ids: str = '',
                        has_user: bool = None, has_abstract: bool = None,
                        has_completed_payment: bool = None, not_speaker: bool = False,
                        not_admin: bool = False, email: str = '', order: str = ''):
    """A page of the event's registrations, for the admin tables and pickers.

    `counts` sizes each tab whatever the search: the roster and the unpaid.
    Whether money is owed is per attendee, not per event: someone in a free
    category owes nothing and belongs on the roster even when other
    categories are charged.
    """
    event = Event.objects.get(id=event_id)
    attendees = filtered_attendees(
        event, status, search, field, ids, has_user=has_user, has_abstract=has_abstract,
        has_completed_payment=has_completed_payment, not_speaker=not_speaker, not_admin=not_admin,
        email=email)
    counts = with_payment_state(event.attendees.all(), event).aggregate(
        registered=Count('id', filter=REGISTERED_Q), unpaid=Count('id', filter=UNPAID_Q))
    total = None
    # Just a tab - no search, ids or exclusions (has_* False excludes too) -
    # so its total is one of the counts already taken.
    if (not search.strip() and not ids and not email.strip() and not not_speaker and not not_admin
            and has_user is None and has_abstract is None and has_completed_payment is None):
        total = {'registered': counts['registered'], 'unpaid': counts['unpaid'],
                 'all': counts['registered'] + counts['unpaid']}.get(status)
    rows = ordered(admin_attendee_rows(attendees), order, attendee_sorts(event))
    page = page_of(rows, offset, limit, total=total, counts=counts)
    attendee_rows_for(event, page['items'])
    return page



@api.get("/event/{event_id}/attendees/export", response=List[AttendeeSchema])
@ensure_event_staff
def export_event_attendees(request, event_id: int, status: str = None, search: str = '',
                           field: str = 'all', ids: str = '', attended: bool = None, order: str = ''):
    """Every registration matching the same filters, unpaged - for what works
    on the whole list: the CSV export, email to all, certificates and name
    tags for a selection spanning pages.

    A selection (`ids`) is fetched whatever tab it was made on, so without a
    `status` it means every state; otherwise the roster, as the page does.
    """
    event = Event.objects.get(id=event_id)
    if status is None:
        status = 'all' if ids else 'registered'
    attendees = filtered_attendees(event, status, search, field, ids, attended=attended)
    return attendee_rows_for(event, list(ordered(admin_attendee_rows(attendees), order, attendee_sorts(event))))

@api.get("/event/{event_id}/registration", response=AttendeeSchema)
def get_my_registration(request, event_id: int):
    user = request.user
    event = Event.objects.get(id=event_id)
    try:
        attendee = admin_attendee_rows(event.attendees).get(user__id=user.id)
        attendee.event = event
        return attendee
    except:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Registration not found"},
            status=404,
        )

@api.get("/event/{event_id}/registration/payment", response=PaymentHistorySchema)
def get_my_registration_payment(request, event_id: int):
    user = request.user
    event = Event.objects.get(id=event_id)
    try:
        attendee = event.attendees.get(user__id=user.id)
        # Get the latest completed payment, or latest payment if none completed
        payment = PaymentHistory.objects.filter(attendee=attendee, status='completed').order_by('-created_at').first()
        if not payment:
            payment = PaymentHistory.objects.filter(attendee=attendee).order_by('-created_at').first()
        if not payment:
            raise PaymentHistory.DoesNotExist()

        # Construct attendee name
        name_parts = [attendee.first_name or '']
        if attendee.middle_initial:
            name_parts.append(attendee.middle_initial)
        name_parts.append(attendee.last_name or '')
        attendee_name = ' '.join(filter(None, name_parts))
        if attendee.korean_name:
            attendee_name = f"{attendee_name} ({attendee.korean_name})" if attendee_name else attendee.korean_name

        return {
            'number': payment.toss_order_id or str(payment.id),
            'checkout_date': payment.created_at.strftime('%Y-%m-%d'),
            'amount': payment.amount,
            'event_id': event.id,
            'event_name': event.name,
            'start_date': event.start_date.strftime('%Y-%m-%d'),
            'end_date': event.end_date.strftime('%Y-%m-%d'),
            'venue': event.venue,
            'venue_ko': event.venue_ko,
            'organizers_en': event.organizers_en,
            'organizers_ko': event.organizers_ko,
            'status': payment.status,
            'payment_type': payment.payment_type,
            'provider': payment.provider,
            'attendee_name': attendee_name,
            'attendee_name_ko': attendee.korean_name or '',
            'attendee_institute': attendee.institute or '',
            'attendee_institute_ko': attendee.institute_ko or '',
        }
    except PaymentHistory.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Payment not found"},
            status=404,
        )
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Registration not found"},
            status=404,
        )

@api.post("/event/{event_id}/attendee/{attendee_id}/update", response=AttendeeUpdateSchema)
@ensure_event_staff
def update_attendee(request, event_id: int, attendee_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)
    attendee = Attendee.objects.get(id=attendee_id, event=event)

    if "is_attended" in data:
        attendee.is_attended = data.get("is_attended", False)

    if "fee_waived" in data:
        attendee.fee_waived = bool(data.get("fee_waived", False))

    # The roles an admin gives; the speaker list's own are added on top
    # whatever is stored here. Kept in display order, each once.
    if "roles" in data:
        roles = data["roles"] if data["roles"] is not None else []
        if not isinstance(roles, list) or any(not isinstance(r, str) or r not in Attendee.ROLES for r in roles):
            return api.create_response(
                request,
                {"code": "invalid_role", "message": "Invalid attendee type"},
                status=400,
            )
        attendee.roles = [r for r in Attendee.ROLES if r in roles]

    # Any of this event's categories, retired ones included: an admin moving
    # someone is not a registrant picking from what is on offer. A category
    # from another event is still refused, since it would price this one.
    if "category" in data:
        raw = data.get("category")
        if raw in (None, ""):
            attendee.category = None
        else:
            try:
                attendee.category = event.registration_categories.get(id=whole_number(raw))
            except RegistrationCategory.DoesNotExist:
                return api.create_response(
                    request,
                    {"code": "invalid_category", "message": "Invalid registration category"},
                    status=400,
                )

    if "first_name" in data or "nationality" in data:
        attendee.first_name = data.get("first_name", "")
        attendee.middle_initial = data.get("middle_initial", "")
        attendee.last_name = data.get("last_name", "")
        attendee.korean_name = data.get("korean_name", "")
        attendee.nationality = data["nationality"]

        # Update institution - accept either an integer ID or a string name
        institute_val = data.get("institute")
        if institute_val:
            try:
                institution = Institution.objects.get(id=int(institute_val))
                attendee.institute = institution.name_en
                attendee.institute_ko = institution.name_ko
            except (ValueError, TypeError):
                # A name rather than an id: the edit modals send back the
                # name they showed when the institute was left alone - the
                # Korean one on a Korean page. Either stored name means no
                # change; taking it as the English name lost that one.
                name = str(institute_val)
                if name not in (attendee.institute, attendee.institute_ko):
                    attendee.institute = name
            except Institution.DoesNotExist:
                return api.create_response(
                    request,
                    {"code": "invalid_institution", "message": "Invalid institution"},
                    status=400,
                )

        attendee.department = data.get("department", "")
        attendee.job_title = data.get("job_title", "")
        attendee.disability = data.get("disability", "")
        attendee.dietary = data.get("dietary", "")

    attendee.save()
    # Read back with everything the row shows - fee, payment status, answers.
    saved = admin_attendee_rows(Attendee.objects.filter(id=attendee.id)).get()
    saved.event = event
    return {"code": "success", "message": "Successfully updated.", "attendee": saved}

@api.post("/event/{event_id}/attendee/{attendee_id}/answers", response=MessageSchema)
@ensure_event_staff
def update_event_answers(request, event_id: int, attendee_id: int):
    data = read_body(request)
    answers = data.get("answers", [])
    references = [a["reference_id"] for a in answers if a["reference_id"] is not None]
    if len(references) != len(set(references)):
        return api.create_response(
            request,
            {"code": "duplicated_references", "message": "Duplicated references found."},
            status=400,
        )
    event = Event.objects.get(id=event_id)
    attendee = Attendee.objects.get(id=attendee_id, event=event)
    custom_answer = CustomAnswer.objects.filter(attendee=attendee)
    custom_answer.delete()
    for a in answers:
        # Validate reference belongs to this event to prevent cross-event data leakage
        reference_question = CustomQuestion.objects.get(id=a["reference_id"], event=event) if not (a["reference_id"] == -1 or a["reference_id"] is None) else None
        CustomAnswer.objects.create(
            reference=reference_question,
            attendee=attendee,
            question=reference_question.question["question"] if reference_question else a["question"],
            answer=a["answer"]
        )
    return {"code": "success", "message": "Answers updated."}

@api.post("/event/{event_id}/verify_invitation_code", response=MessageSchema)
def verify_invitation_code(request, event_id: int):
    """Verify invitation code for an event"""
    try:
        event = Event.objects.get(id=event_id)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )
    if not event.invitation_code:
        return {"code": "success", "message": "No invitation code required."}
    data = read_body(request)
    submitted_code = data.get("invitation_code", "").strip().upper()
    if submitted_code != event.invitation_code:
        return api.create_response(
            request,
            {"code": "invalid_invitation_code", "message": "Invalid invitation code. Please check and try again."},
            status=400,
        )
    return {"code": "success", "message": "Valid invitation code."}

@api.post("/event/{event_id}/register", response=MessageSchema)
def register_event(request, event_id: int):
    # get the deadline for registration
    user = request.user
    event = Event.objects.get(id=event_id)
    if event.registration_deadline is not None and datetime.now().date() > event.registration_deadline:
            return api.create_response(
                request,
                {"code": "deadline_passed", "message": "Sorry, registration deadline has passed."},
                status=400,
            )
    if event.capacity > 0 and event.capacity <= event.attendees.count():
        return api.create_response(
            request,
            {"code": "event_full", "message": "Sorry, event is full."},
            status=400,
        )

    if event.attendees.filter(user=user).exists():
        return api.create_response(
            request,
            {"code": "already_registered", "message": "You are already registered."},
            status=400,
        )

    data = read_body(request)

    # Validate invitation code if event is invitation-only
    if event.invitation_code:
        submitted_code = data.get("invitation_code", "").strip().upper()
        if submitted_code != event.invitation_code:
            return api.create_response(
                request,
                {"code": "invalid_invitation_code", "message": "Invalid invitation code. Please check and try again."},
                status=400,
            )
    questions = list(event.custom_questions.all())
    for q in questions:
        if q.question["type"] == "select":
            for oidx, option in enumerate(q.question["options"]):
                if not data.get(f"{q.id}"):
                    return api.create_response(
                        request,
                        {"code": "missing_answer", "message": "Please select an option for the question: "+ q.question['question']},
                        status=400,
                    )

    # Get institution by ID to retrieve both English and Korean names
    institute_id = data.get("institute")
    if institute_id:
        try:
            institution = Institution.objects.get(id=int(institute_id))
            institute_name_en = institution.name_en
            institute_name_ko = institution.name_ko
        except (Institution.DoesNotExist, ValueError):
            return api.create_response(
                request,
                {"code": "invalid_institution", "message": "Invalid institution"},
                status=400,
            )
    else:
        return api.create_response(
            request,
            {"code": "missing_institute", "message": "Institute is required"},
            status=400,
        )

    # Only accept a category the event actually offers, otherwise someone could
    # post another event's category id and pay its price.
    category = event.category_by_id(data.get("category"))
    if category is None:
        category = event.active_categories[0] if event.active_categories else None

    attendee = Attendee.objects.create(
        user=user,
        event=event,
        category=category,
        first_name=data.get("first_name", ""),
        middle_initial=data.get("middle_initial", ""),
        last_name=data.get("last_name", ""),
        korean_name=data.get("korean_name", ""),
        nationality=data["nationality"],
        institute=institute_name_en,
        institute_ko=institute_name_ko,
        department=data.get("department", ""),
        job_title=data.get("job_title", ""),
        disability=data.get("disability", ""),
        dietary=data.get("dietary", "")
    )

    answers = []
    for q in questions:
        if q.question["type"] == "checkbox":
            answer = '\n'.join([f"- {option}: {data.get(f"{q.id}_{oidx}")}" for oidx, option in enumerate(q.question["options"])])
        else:
            answer = data.get(f"{q.id}")
        answers.append(CustomAnswer(
            reference=q,
            attendee=attendee,
            question=q.question["question"],
            # A question left unanswered is stored blank; required ones were
            # checked above.
            answer=answer if answer is not None else ''
        ))
    CustomAnswer.objects.bulk_create(answers)

    event.attendees.add(attendee)

    reply_to = event.main_admin.email if event.main_admin else None
    send_mail.delay_on_commit(
        render_email_template(event.email_template_registration.subject, {"event": event, "attendee": attendee}),
        render_email_template(event.email_template_registration.body, {"event": event, "attendee": attendee}),
        user.email,
        reply_to=reply_to,
        rich=True,
        attachments=template_attachment_paths(event.email_template_registration),
    )

    return {"code": "success", "message": "Successfully registered."}

@api.post("/event/{event_id}/attendee/{attendee_id}/deregister", response=MessageSchema)
@ensure_event_staff
def deregister_event(request, event_id: int, attendee_id: int):
    event = Event.objects.get(id=event_id)
    Attendee.objects.get(id=attendee_id, event=event).delete()
    return {"code": "success", "message": "Successfully deregistered!"}

@api.post("/event/{event_id}/change-request", response=MessageSchema)
def request_change(request, event_id: int):
    user = request.user
    event = Event.objects.get(id=event_id)

    # Verify user is registered for this event
    try:
        attendee = Attendee.objects.get(user=user, event=event)
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_registered", "message": "You are not registered for this event."},
            status=400,
        )

    data = read_body(request)
    message = data.get("message", "").strip()

    if not message:
        return api.create_response(
            request,
            {"code": "empty_message", "message": "Please provide a message."},
            status=400,
        )

    # Send email to all event admins
    admin_emails = list(event.admins.values_list('email', flat=True))

    if not admin_emails:
        return api.create_response(
            request,
            {"code": "no_admins", "message": "No administrators configured for this event."},
            status=400,
        )

    # Build attendee name
    attendee_name = f"{attendee.first_name} {attendee.last_name}"
    if attendee.korean_name:
        attendee_name += f" ({attendee.korean_name})"

    subject = f"[KASRA Events] Registration Change Request from {attendee_name}"
    body = f"""A registration change/cancellation request has been received.

Event: {event.name}
Attendee: {attendee_name}
Email: {user.email}
Institute: {attendee.institute}

Request Message:
{message}

Please review and respond to this request.
"""

    for admin_email in admin_emails:
        send_mail.delay_on_commit(subject, body, admin_email)

    return {"code": "success", "message": "Your request has been submitted."}

def clean_abstract_title(raw):
    """The title as stored, or None when it cannot be: missing, blank, or
    longer than the column holds. Checked before the file is stored, since a
    transaction cannot take back a file."""
    title = raw.strip() if isinstance(raw, str) else ''
    return title if title and len(title) <= Abstract._meta.get_field('title').max_length else None


def store_abstract_file(file_name, raw):
    """Decode, validate and save an uploaded abstract file.

    Returns (file_path, None, None) on success, or (None, code, message) when
    the file is refused. Shared by a registrant's own submission and an admin
    adding one for them, so both accept exactly the same files.
    """
    # An absent file used to reach the decoder and be reported as bad encoding,
    # which sent people looking at their document rather than at the upload.
    raw = raw or ""
    if not isinstance(raw, str) or "," not in raw or raw in ("null", "undefined"):
        return None, "no_file", "No abstract file was received. Please attach the file and try again."
    try:
        file_content = base64.b64decode(raw.split(",", 1)[1])
    except (ValueError, IndexError):
        return None, "invalid_file", "The uploaded file did not arrive intact. Please try uploading it again."

    # Validate file upload for security
    is_valid, error_message = validate_abstract_file(file_name, file_content)
    if not is_valid:
        return None, "invalid_file", error_message

    # Use sanitized filename
    safe_filename = sanitize_filename(file_name)
    file_path = f"abstracts/{uuid.uuid4()}/{safe_filename}"
    default_storage.save(file_path, ContentFile(file_content))
    return file_path, None, None


def send_abstract_confirmation(event, attendee, abstract):
    """The submission confirmation, to the registrant's address."""
    to = attendee.email
    template = event.email_template_abstract_submission
    if not to or template is None:
        return
    reply_to = event.main_admin.email if event.main_admin else None
    send_mail.delay_on_commit(
        render_email_template(template.subject, {"event": event, "abstract": abstract}),
        render_email_template(template.body, {"attendee": attendee, "event": event, "abstract": abstract}),
        to,
        reply_to=reply_to,
        rich=True,
        attachments=template_attachment_paths(template),
    )


@api.post("/event/{event_id}/abstract", response=MessageSchema)
def submit_abstract(request, event_id: int):
    event = Event.objects.get(id=event_id)

    def reject(code, message):
        """Refuse the submission, saying why in the log as well as the response.

        Django logs every 400 as a bare "Bad Request: /api/event/N/abstract",
        which is the same line for a missing file, a passed deadline and an
        unpaid registration - so the log alone could not tell them apart.
        """
        logger.warning(
            "Abstract submission refused: code=%s event=%s user=%s",
            code, event_id, getattr(request.user, 'username', None),
        )
        return api.create_response(request, {"code": code, "message": message}, status=400)

    if not event.accepts_abstract:
        return reject("not_accepted", "This event does not accept abstracts.")
    if event.abstract_submission_type == 'external':
        return reject("external_abstract", "This event uses an external abstract submission system.")

    attendee = Attendee.objects.get(user=request.user, event=event)
    if attendee.abstracts.filter(event_id=event_id).exists():
        return reject("already_submitted", "You have already submitted an abstract.")

    # An unpaid registration is not final, so it does not carry submission
    # rights - otherwise the deadline could be met, and a slot taken, by someone
    # who never pays. Free tiers are never "outstanding" and so pass straight
    # through.
    if attendee.has_outstanding_payment:
        return reject("payment_required", "Please complete your registration payment before submitting an abstract.")

    data = read_body(request)
    # A listed speaker who has not submitted yet is still let in after the
    # deadline: their talk is already on the programme and the abstract is
    # owed, not competing for a slot. Chairs give no talk, so the deadline
    # holds for them. One abstract each still applies (checked above).
    is_listed_speaker = event.speakers.filter(
        email__iexact=attendee.email, is_speaker=True).exists() if attendee.email else False
    if (event.abstract_deadline is not None and datetime.now().date() > event.abstract_deadline
            and not is_listed_speaker):
        return reject("deadline_passed", "Sorry, abstract submission deadline has passed.")
    
    # An event created without the field leaves it empty, which means no limit
    # - comparing None with 0 failed every submission with a server error.
    if (event.capacity_abstract or 0) > 0 and event.capacity_abstract <= event.abstracts.count():
        return reject("event_full", "Sorry, abstract submission limit reached.")

    # create the abstract with the post json data. The required fields are
    # read before the file is stored: a transaction cannot take back a file.
    data = read_body(request)
    title = clean_abstract_title(data.get("title"))
    if title is None:
        return reject("missing_title", "Enter the abstract title (at most 1000 characters).")
    file_path, code, message = store_abstract_file(data["file_name"], data.get("file_content"))
    if file_path is None:
        return reject(code, message)

    # type/wants_short_talk are derived in Abstract.save(), so only the
    # requested presentation format needs to be validated here.
    presentation_type = data.get("presentation_type", "poster")
    if presentation_type not in dict(Abstract.PRESENTATION_TYPE_CHOICES):
        presentation_type = "poster"

    abstract = Abstract.objects.create(
        attendee=attendee,
        event=event,
        title=title,
        presentation_type=presentation_type,
        file_path=file_path,
    )

    send_abstract_confirmation(event, attendee, abstract)

    return {"code": "success", "message": "Successfully submitted!"}


@api.post("/event/{event_id}/admin/abstract/add", response=MessageSchema)
@ensure_event_staff
def add_abstract_for_attendee(request, event_id: int):
    """An event admin adds an abstract on a registrant's behalf.

    For an abstract that arrived some other way - by email, on paper. The admin
    is the override, so the deadline, the payment gate and the abstract limit do
    not apply; one abstract per registrant still does, and the file goes through
    the same checks as a registrant's own upload. No confirmation is sent
    unless the admin asks for one.
    """
    event = Event.objects.get(id=event_id)
    data = read_body(request)

    def reject(code, message):
        return api.create_response(request, {"code": code, "message": message}, status=400)

    if not event.accepts_abstract:
        return reject("not_accepted", "This event does not accept abstracts.")

    attendee = Attendee.objects.filter(id=data.get("attendee_id"), event=event).first()
    if attendee is None:
        return reject("invalid_attendee", "Choose a registrant of this event.")
    if attendee.abstracts.filter(event=event).exists():
        return reject("already_submitted", "This registrant already has an abstract.")

    title = clean_abstract_title(data.get("title"))
    if title is None:
        return reject("missing_title", "Enter the abstract title (at most 1000 characters).")

    presentation_type = data.get("presentation_type", "poster")
    if presentation_type not in dict(Abstract.PRESENTATION_TYPE_CHOICES):
        presentation_type = "poster"

    file_path, code, message = store_abstract_file(data.get("file_name") or "", data.get("file_content"))
    if file_path is None:
        return reject(code, message)

    abstract = Abstract.objects.create(
        attendee=attendee, event=event, title=title,
        presentation_type=presentation_type, file_path=file_path,
    )
    if data.get("send_confirmation"):
        send_abstract_confirmation(event, attendee, abstract)
    logger.info("Abstract %s added by admin %s for attendee %s",
                abstract.id, request.user.username, attendee.id)
    return {"code": "success", "message": "Abstract added."}

@api.get("/event/{event_id}/speakers", response=List[PublicSpeakerSchema], auth=None)
def get_speakers(request, event_id: int):
    # Public, so it follows the event page's visibility and leaves out each
    # speaker's address and payment state. The admin table uses the route below.
    event = Event.objects.filter(id=event_id).first()
    if event is None or event_hidden_from(request.user, event):
        return api.create_response(
            request,
            {"code": "not_found", "message": "Event not found."},
            status=404,
        )
    return event.speakers.all()

@api.get("/event/{event_id}/admin/speakers", response=List[SpeakerSchema])
@ensure_event_staff
def get_speakers_for_admin(request, event_id: int):
    event = Event.objects.get(id=event_id)
    speakers = list(event.speakers.all())
    registrations = registrations_by_email(event, [s.email for s in speakers])
    for speaker in speakers:
        attendees = lookup_registrations(registrations, speaker.email)
        speaker.is_registered = bool(attendees)
        speaker.has_paid = any(p.status == 'completed' for a in attendees for p in a.payment_list)
        abstracts = sorted((ab for a in attendees for ab in a.abstract_list if ab.event_id == event.id),
                           key=lambda ab: ab.id)
        speaker.abstract_title = abstracts[0].title if abstracts else ''
    return speakers

@api.post("/event/{event_id}/speaker/add", response=MessageSchema)
@ensure_event_staff
def add_speaker(request, event_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)

    if not data.get("name") or not data.get("email") or not data.get("affiliation") or data.get("is_domestic") is None or not data.get("type"):
        return api.create_response(
            request,
            {"code": "missing_fields", "message": "Please fill all fields."},
            status=400,
        )

    # One entry per person. Email is the identity here - it is what the fee
    # waiver matches on - so a second row for the same address would give the
    # event two speakers that are really one.
    if event.speakers.filter(email__iexact=data["email"].strip()).exists():
        return api.create_response(
            request,
            {"code": "duplicate_speaker",
             "message": "This person is already on the speaker list."},
            status=400,
        )

    is_speaker = _as_bool(data.get("is_speaker", True))
    is_chair = _as_bool(data.get("is_chair", False))
    if not (is_speaker or is_chair):
        return api.create_response(
            request,
            {"code": "missing_role", "message": "Tick speaker, chair, or both."},
            status=400,
        )

    speaker = event.speakers.create(
        name=data["name"],
        korean_name=data.get("korean_name", ""),
        email=data["email"],
        affiliation=data["affiliation"],
        affiliation_ko=data.get("affiliation_ko", ""),
        is_domestic=data["is_domestic"],
        type=data["type"],
        # Never for someone who has already paid - whatever the form says.
        is_payment_exempt=(_as_bool(data.get("is_payment_exempt", True))
                           and not has_paid_for(event, data["email"])),
        is_speaker=is_speaker,
        is_chair=is_chair,
    )
    return {"code": "success", "message": "Speaker added."}

@api.post("/event/{event_id}/speaker/{speaker_id}/update", response=MessageSchema)
@ensure_event_staff
def update_speaker(request, event_id: int, speaker_id: int):
    event = Event.objects.get(id=event_id)
    speaker = event.speakers.get(id=speaker_id)
    data = read_body(request)

    if event.speakers.filter(email__iexact=data["email"].strip()).exclude(id=speaker.id).exists():
        return api.create_response(
            request,
            {"code": "duplicate_speaker",
             "message": "Another speaker on this event already uses that email address."},
            status=400,
        )

    speaker.name = data["name"]
    speaker.korean_name = data.get("korean_name", "")
    speaker.email = data["email"]
    speaker.affiliation = data["affiliation"]
    speaker.affiliation_ko = data.get("affiliation_ko", "")
    speaker.is_domestic = data["is_domestic"]
    speaker.type = data["type"]
    if "is_payment_exempt" in data:
        speaker.is_payment_exempt = _as_bool(data["is_payment_exempt"])
    if "is_speaker" in data or "is_chair" in data:
        is_speaker = _as_bool(data.get("is_speaker", speaker.is_speaker))
        is_chair = _as_bool(data.get("is_chair", speaker.is_chair))
        if not (is_speaker or is_chair):
            return api.create_response(
                request,
                {"code": "missing_role", "message": "Tick speaker, chair, or both."},
                status=400,
            )
        speaker.is_speaker, speaker.is_chair = is_speaker, is_chair
    # Checked last, against the address as it now stands: a paid registration
    # is never exempted, whatever the form sent.
    if speaker.is_payment_exempt and has_paid_for(event, speaker.email):
        speaker.is_payment_exempt = False
    speaker.save()
    return {"code": "success", "message": "Speaker updated."}

@api.post("/event/{event_id}/speaker/{speaker_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_speaker(request, event_id: int, speaker_id: int):
    event = Event.objects.get(id=event_id)
    speaker = event.speakers.get(id=speaker_id)
    speaker.delete()
    return {"code": "success", "message": "Speaker deleted."}

@api.post("/event/{event_id}/send_emails", response=MessageSchema)
@ensure_event_staff
def send_emails(request, event_id: int):
    event = Event.objects.get(id=event_id)
    data = read_body(request)

    # Sanitize subject to prevent email header injection
    subject = sanitize_email_header(data.get('subject', ''))
    body = data.get('body', '')

    if not subject:
        return api.create_response(
            request,
            {"code": "invalid_subject", "message": "Subject is required."},
            status=400,
        )

    recipients = data["to"].split("; ")
    valid_recipients = []

    for recipient in recipients:
        recipient = recipient.strip()
        if validate_email_format(recipient):
            valid_recipients.append(recipient)

    if not valid_recipients:
        return api.create_response(
            request,
            {"code": "invalid_recipients", "message": "No valid email addresses provided."},
            status=400,
        )

    # Parse CC recipients
    cc_raw = data.get('cc', '')
    valid_cc = []
    if cc_raw:
        for cc in cc_raw.split("; "):
            cc = cc.strip()
            if validate_email_format(cc):
                valid_cc.append(cc)

    # Uploaded through the same editor endpoint as the body's images, so they
    # arrive as /media/ URLs and are validated the same way.
    attachments = clean_attachment_paths(data.get('attachments'))

    # The subject and body are templates, like the automatic emails: rendered
    # once per recipient with that recipient's registration, so a body can say
    # "Dear {{ attendee.first_name }}". A broken template fails here, before
    # anything is queued, rather than in the worker after half have gone out.
    try:
        render_email_template(subject, {"event": event, "attendee": None, "abstract": None})
        render_email_template(body, {"event": event, "attendee": None, "abstract": None})
    except TemplateSyntaxError as exc:
        # The admin sees the reason in the modal; keep a copy here so a report
        # of "it says 400" can be traced to the exact construct that failed.
        logger.warning('Manual email for event %s refused, template error: %s', event.id, exc)
        return api.create_response(
            request,
            {"code": "invalid_template", "message": f"The message could not be rendered: {exc}"},
            status=400,
        )

    reply_to = event.main_admin.email if event.main_admin else None
    registrations = registrations_by_email(event, valid_recipients)
    for recipient in valid_recipients:
        # An address with no registration (a CC'd colleague, say) still gets the
        # email; the attendee variables just render empty.
        matches = lookup_registrations(registrations, recipient)
        attendee = matches[0] if matches else None
        # Their abstract too, so one email to every presenter can branch on
        # {% if abstract.presentation_type == "..." %} and name the title.
        abstract = min((ab for ab in attendee.abstract_list if ab.event_id == event.id),
                       key=lambda ab: ab.id, default=None) if attendee else None
        context = {"event": event, "attendee": attendee, "abstract": abstract}
        send_mail.delay_on_commit(
            render_email_template(subject, context),
            render_email_template(body, context),
            recipient, reply_to=reply_to,
            cc=valid_cc if valid_cc else None,
            rich=True, attachments=attachments,
        )

    return {"code": "success", "message": f"Emails sent to {len(valid_recipients)} recipients."}

@api.post("/event/{event_id}/invitations", response=MessageSchema)
@ensure_event_staff
def send_invitations(request, event_id: int):
    """Email a personal registration link to each address.

    The subject and body arrive already edited in the modal; they are still
    templates, rendered per recipient so each gets their own link.
    """
    event = Event.objects.get(id=event_id)
    data = read_body(request)

    subject = sanitize_email_header(data.get('subject', ''))
    body = data.get('body', '')
    if not subject:
        return api.create_response(
            request, {"code": "invalid_subject", "message": "Subject is required."}, status=400)
    if '{{ invitation_link }}' not in body and '{{invitation_link}}' not in body:
        return api.create_response(
            request,
            {"code": "missing_link",
             "message": "The body must contain {{ invitation_link }}, or nobody can accept."},
            status=400,
        )

    emails = []
    for raw in data.get('emails') or []:
        email = (raw or '').strip()
        if validate_email_format(email) and email.lower() not in {e.lower() for e in emails}:
            emails.append(email)
    if not emails:
        return api.create_response(
            request,
            {"code": "invalid_recipients", "message": "No valid email addresses provided."},
            status=400,
        )

    template = ensure_invitation_template(event)
    created = invitations.send(
        event, emails, subject, body,
        fee_waived=bool(data.get('fee_waived', False)),
        as_speaker=bool(data.get('as_speaker', False)),
        as_chair=bool(data.get('as_chair', False)),
        invited_by=request.user,
        attachments=template_attachment_paths(template),
    )
    return {"code": "success", "message": f"Invitations sent to {len(created)} recipients."}


@api.get("/invitation/{token}", response=InvitationSchema, auth=None)
@rate_limit(max_requests=30, window_seconds=60)
def get_invitation(request, token: str):
    """What the invite page shows before the person logs in. Public: the
    token itself is the secret, and a 404 gives away nothing."""
    try:
        invitation = EventInvitation.objects.select_related('event').get(token=token)
    except EventInvitation.DoesNotExist:
        return api.create_response(
            request, {"code": "not_found", "message": "Invitation not found."}, status=404)
    return invitation


@api.post("/invitation/{token}/accept", response=MessageSchema)
def accept_invitation(request, token: str):
    """Register the logged-in user through their invitation."""
    try:
        invitation = EventInvitation.objects.select_related('event').get(token=token)
    except EventInvitation.DoesNotExist:
        return api.create_response(
            request, {"code": "not_found", "message": "Invitation not found."}, status=404)
    try:
        invitations.accept(invitation, request.user)
    except invitations.InvitationError as exc:
        return api.create_response(
            request, {"code": exc.code, "message": exc.message},
            status=403 if exc.code == 'wrong_account' else 400)
    return {"code": "success", "message": "Registered."}


@api.post("/event/{event_id}/send_certificate", response=MessageSchema)
@ensure_event_staff
def send_certificate(request, event_id: int):
    """Send a certificate PDF to an email address."""
    data = read_body(request)
    email = data.get("email")
    pdf_base64 = data.get("pdf_base64")
    attendee_id = data.get("attendee_id")
    attendee_type = data.get("attendee_type", "attendee")  # "attendee" or "onsite"

    if not email or not pdf_base64:
        return api.create_response(
            request,
            {"code": "missing_data", "message": "Email and PDF data are required."},
            status=400,
        )

    event = Event.objects.get(id=event_id)

    # Look up the actual attendee
    attendee = None
    if attendee_id:
        if attendee_type == "onsite":
            try:
                attendee = OnSiteAttendee.objects.get(id=attendee_id, event=event)
            except OnSiteAttendee.DoesNotExist:
                pass
        else:
            try:
                attendee = Attendee.objects.get(id=attendee_id, event=event)
            except Attendee.DoesNotExist:
                pass

    if attendee is None:
        return api.create_response(
            request,
            {"code": "attendee_not_found", "message": "Attendee not found."},
            status=404,
        )

    email_context = {"event": event, "attendee": attendee}
    subject = render_email_template(event.email_template_certificate.subject, email_context)
    body = render_email_template(event.email_template_certificate.body, email_context)

    reply_to = event.main_admin.email if event.main_admin else None
    send_mail_with_attachment.delay_on_commit(
        subject,
        body,
        email,
        f"Certificate_{attendee.first_name.replace(' ', '_')}.pdf",
        pdf_base64,
        reply_to=reply_to,
        rich=True,
        attachments=template_attachment_paths(event.email_template_certificate),
    )
    return {"code": "success", "message": "Certificate sent."}

@api.get("/event/{event_id}/reviewers", response=List[AttendeeSchema])
@ensure_event_staff
def get_reviewers(request, event_id: int):
    event = Event.objects.get(id=event_id)
    reviewers = list(admin_attendee_rows(event.reviewers))
    for reviewer in reviewers:
        reviewer.event = event
    return reviewers

@api.post("/event/{event_id}/reviewer/add", response=MessageSchema)
@ensure_event_staff
def add_reviewer(request, event_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)
    attendee = Attendee.objects.get(event=event, id=data["id"])
    # check if the user is already a reviewer
    if event.reviewers.filter(id=attendee.id).exists():
        return api.create_response(
            request,
            {"code": "already_reviewer", "message": "User is already a reviewer."},
            status=400,
        )
    event.reviewers.add(attendee)
    AbstractVote.objects.create(reviewer=attendee)
    return {"code": "success", "message": "Reviewer added."}

@api.post("/event/{event_id}/reviewer/{reviewer_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_reviewer(request, event_id: int, reviewer_id: int):
    event = Event.objects.get(id=event_id)
    attendee = Attendee.objects.get(event=event, id=reviewer_id)
    event.reviewers.remove(attendee)
    AbstractVote.objects.get(reviewer=attendee).delete()
    return {"code": "success", "message": "Reviewer deleted."}

def abstract_type_search(term):
    """Presentation types whose name contains `term`, for searching by type."""
    term = (term or '').strip().lower()
    return [code for code, label in Abstract.PRESENTATION_TYPE_CHOICES
            if term in label.lower() or term in code]


def filtered_abstracts(event, type='', search='', field='all', ids='', types=''):
    """The event's abstracts narrowed as the admin table asks: by presentation
    type (the chips), a search over title, presenter and institute, or ids.

    Searching by type matches the English labels here; `types` carries the
    codes whose label in the admin's own language matched, which only the
    browser knows, so a Korean search finds them too.
    """
    matched_types = abstract_type_search(search) + [t for t in types.split(',') if t]
    fields = {
        'title': ['title'],
        'presenter': ['presenter_name', 'presenter_name_mi', 'attendee__korean_name'],
        'institute': ['attendee__institute', 'attendee__institute_ko'],
    }
    abstracts = event.abstracts.annotate(
        presenter_name=full_name('attendee__first_name', 'attendee__middle_initial', 'attendee__last_name')[0],
        presenter_name_mi=full_name('attendee__first_name', 'attendee__middle_initial', 'attendee__last_name')[1])
    if field == 'type':
        abstracts = abstracts.filter(presentation_type__in=matched_types) if search.strip() else abstracts
    else:
        query = search_q(search, field, fields)
        if search.strip() and field == 'all':
            query |= Q(presentation_type__in=matched_types)
        abstracts = abstracts.filter(query)
    if type:
        abstracts = abstracts.filter(presentation_type=type)
    if ids:
        abstracts = abstracts.filter(id__in=parse_ids(ids))
    return abstracts.order_by('id')


_presenter = full_name('attendee__first_name', 'attendee__middle_initial', 'attendee__last_name')[1]
ABSTRACT_SORTS = {
    'id': ['id'],
    'title': [text_sort('title')],
    'presenter': [text_sort(_presenter)],
    'presenter_ko': [text_sort_or('attendee__korean_name', _presenter)],
    'type': ['presentation_type'],
    'votes': [Count('votes', distinct=True)],
}


def abstract_rows(event, abstracts):
    """Abstracts with their author's full registration and vote count loaded.

    The admin table: every submission with its author's full registration.
    Reviewers use /review/abstracts, which shows them far less.
    """
    abstracts = list(
        abstracts
        .select_related('attendee__user__institute', 'attendee__category')
        .prefetch_related(*attendee_prefetches('attendee__'))
        .annotate(vote_count=Count('votes', distinct=True))
    )
    for abstract in abstracts:
        if abstract.attendee is not None:
            abstract.attendee.event = event
    return abstracts


@api.get("/event/{event_id}/abstracts", response=AbstractPageSchema)
@ensure_event_staff
def get_abstracts(request, event_id: int, type: str = '', search: str = '', field: str = 'all',
                  offset: int = 0, limit: int = 10, ids: str = '', types: str = '', order: str = ''):
    """A page of the event's abstracts. `counts` holds each presentation
    type's total, and 'all', whatever the search - the chips above the table."""
    event = Event.objects.get(id=event_id)
    counts = dict(event.abstracts.values_list('presentation_type').annotate(n=Count('id')).order_by())
    counts['all'] = sum(counts.values())
    abstracts = ordered(filtered_abstracts(event, type, search, field, ids, types), order, ABSTRACT_SORTS)
    total = abstracts.count()
    offset, limit = page_bounds(offset, limit)
    return {'items': abstract_rows(event, abstracts[offset:offset + limit]), 'total': total,
            'offset': offset, 'limit': limit, 'counts': counts}


@api.get("/event/{event_id}/abstracts/export", response=List[AbstractShortSchema])
@ensure_event_staff
def export_abstracts(request, event_id: int, type: str = '', search: str = '', field: str = 'all',
                     ids: str = '', types: str = '', order: str = ''):
    """Every abstract matching the same filters, unpaged - to email their
    presenters."""
    event = Event.objects.get(id=event_id)
    return abstract_rows(event, ordered(filtered_abstracts(event, type, search, field, ids, types),
                                        order, ABSTRACT_SORTS))

def reviewer_attendee(user, event):
    """This user's registration on `event` if they review for it, else None.

    event.reviewers is a M2M to Attendee, so a User is never "in" it - the
    test has to go through the registration.
    """
    if not user.is_authenticated:
        return None
    return event.reviewers.filter(user=user).first()

@api.get("/event/{event_id}/review/abstracts", response=List[ReviewAbstractShortSchema])
def get_abstracts_for_review(request, event_id: int):
    event = Event.objects.get(id=event_id)
    if reviewer_attendee(request.user, event) is None:
        return api.create_response(
            request,
            {"code": "permission_denied", "message": "Permission denied"},
            status=403,
        )
    # Reviewers only score the abstracts in competition, so invited and
    # plenary talks are not shown to them at all.
    return event.abstracts.exclude(
        presentation_type__in=Abstract.NON_REVIEWABLE_PRESENTATION_TYPES).select_related('attendee')

ABSTRACT_MEDIA_RE = re.compile(r'abstracts/([0-9a-fA-F-]{36})/')

@api.get("/media-auth/abstract", auth=None)
def authorize_abstract_file(request):
    """Caddy's forward_auth check before it serves anything under /media/abstracts/.

    An abstract file is unpublished work, so only its author and the event's
    admins may download it. Reviewers read the converted body in the page
    instead. Caddy sends the requested path in X-Forwarded-Uri; only the
    status code of this response matters.
    """
    from django.http import HttpResponse

    user = request.user
    if not user.is_authenticated:
        return HttpResponse(status=401)
    match = ABSTRACT_MEDIA_RE.search(request.headers.get('X-Forwarded-Uri', ''))
    abstract = None
    if match:
        abstract = (Abstract.objects.select_related('attendee', 'event')
                    .filter(file_path__startswith=f"abstracts/{match.group(1)}/").first())
    if abstract is None:
        return HttpResponse(status=404)
    is_author = abstract.attendee is not None and abstract.attendee.user_id == user.id
    is_admin = user.is_staff or abstract.event.admins.filter(id=user.id).exists()
    return HttpResponse(status=200 if (is_author or is_admin) else 403)

@api.get("/event/{event_id}/abstract", response=AbstractUserSchema)
def get_user_abstract(request, event_id: int, include_body: bool = False):
    """The user's own abstract. The converted body only with include_body:
    the preview page shows it, other callers need only the title and type."""
    user = request.user
    event = Event.objects.get(id=event_id)
    try:
        attendee = admin_attendee_rows(Attendee.objects.filter(event=event)).get(user=user)
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_registered", "message": "You are not registered for this event."},
            status=404,
        )
    try:
        abstract = attendee.abstracts.get(event_id=event_id)
    except Abstract.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Abstract not found."},
            status=404,
        )
    # The schema nests the full registration; hand it the one just loaded.
    attendee.event = event
    abstract.attendee = attendee
    if include_body:
        abstract.body = AbstractSchema.resolve_body(abstract)
    return abstract

@api.get("/event/{event_id}/abstract/{abstract_id}", response=ReviewAbstractSchema)
def get_abstract(request, event_id: int, abstract_id: int):
    """One abstract for scoring: its text, title and who wrote it."""
    user = request.user
    event = Event.objects.get(id=event_id)
    is_admin = user.is_staff or event.admins.filter(id=user.id).exists()
    if not (is_admin or reviewer_attendee(user, event) is not None):
        return api.create_response(
            request,
            {"code": "permission_denied", "message": "Permission denied"},
            status=403,
        )
    abstracts = event.abstracts.all()
    if not is_admin:
        abstracts = abstracts.exclude(
            presentation_type__in=Abstract.NON_REVIEWABLE_PRESENTATION_TYPES)
    abstract = abstracts.filter(id=abstract_id).first()
    if abstract is None:
        return api.create_response(
            request, {"code": "not_found", "message": "Abstract not found."}, status=404)
    return abstract

@api.post("/event/{event_id}/abstract/{abstract_id}/update", response=MessageSchema)
@ensure_event_staff
def update_abstract(request, event_id: int, abstract_id: int):
    event = Event.objects.get(id=event_id)
    abstract = event.abstracts.get(id=abstract_id)
    data = read_body(request)
    title = clean_abstract_title(data.get("title"))
    if title is None:
        return api.create_response(
            request, {"code": "missing_title", "message": "Enter the abstract title (at most 1000 characters)."},
            status=400)
    abstract.title = title
    presentation_type = data.get("presentation_type", abstract.presentation_type)
    if presentation_type in dict(Abstract.PRESENTATION_TYPE_CHOICES):
        abstract.presentation_type = presentation_type
    abstract.save()
    return {"code": "success", "message": "Abstract updated."}

@api.post("/event/{event_id}/abstract/{abstract_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_abstract(request, event_id: int, abstract_id: int):
    event = Event.objects.get(id=event_id)
    abstract = event.abstracts.get(id=abstract_id)
    abstract.delete()
    return {"code": "success", "message": "Abstract deleted."}

@api.get("/event/{event_id}/reviewer", response=bool)
def is_reviewer(request, event_id: int):
    event = Event.objects.get(id=event_id)
    if not event.accepts_abstract:
        return False # Event does not accept abstracts
    user = request.user
    try:
        attendee = Attendee.objects.get(user=user, event_id=event_id)
    except Attendee.DoesNotExist:
        return False # User is not registered to the event
    return event.reviewers.filter(id=attendee.id).exists()

@api.get("/event/{event_id}/reviewer/vote", response=ReviewerVoteSchema)
def get_reviewer_votes(request, event_id: int):
    event = Event.objects.get(id=event_id)
    if not event.accepts_abstract:
        return api.create_response(
            request,
            {"code": "not_accepted", "message": "This event does not accept abstracts."},
            status=400,
        )
    if event.abstract_deadline is not None and datetime.now().date() < event.abstract_deadline:
        return api.create_response(
            request,
            {"code": "deadline_not_passed", "message": "Abstract submission deadline has not passed."},
            status=400,
        )
    reviewer = reviewer_attendee(request.user, event)
    if reviewer is None:
        return api.create_response(
            request,
            {"code": "permission_denied", "message": "Permission denied"},
            status=403,
        )
    votes, _ = AbstractVote.objects.get_or_create(reviewer=reviewer)
    prefetch_related_objects([votes], Prefetch(
        'voted_abstracts', queryset=Abstract.objects.select_related('attendee')))
    return votes

@api.post("/event/{event_id}/reviewer/vote", response=MessageSchema)
def vote_abstract(request, event_id: int):
    event = Event.objects.get(id=event_id)
    if not event.accepts_abstract:
        return api.create_response(
            request,
            {"code": "not_accepted", "message": "This event does not accept abstracts."},
            status=400,
        )
    if event.abstract_deadline is not None and datetime.now().date() < event.abstract_deadline:
        return api.create_response(
            request,
            {"code": "deadline_not_passed", "message": "Abstract submission deadline has not passed."},
            status=400,
        )
    reviewer = reviewer_attendee(request.user, event)
    if reviewer is None:
        return api.create_response(
            request,
            {"code": "permission_denied", "message": "Permission denied"},
            status=403,
        )
    data = read_body(request)
    # Every vote is checked before any is recorded, so a ballot that is
    # refused records nothing rather than the votes ahead of the bad one.
    ballot_ids = data["voted_abstracts"]
    if not isinstance(ballot_ids, list):
        return api.create_response(
            request, {"code": "invalid_ballot", "message": "voted_abstracts must be a list of abstract ids."},
            status=400)
    abstracts = []
    for abstract_id in ballot_ids:
        # Validate abstract belongs to this event to prevent cross-event voting
        abstract_id = whole_number(abstract_id)
        abstract = Abstract.objects.filter(id=abstract_id, event=event).first() if abstract_id else None
        if abstract is None:
            return api.create_response(
                request, {"code": "not_found", "message": "Abstract not found."}, status=400)
        if not abstract.is_reviewable:
            return api.create_response(
                request,
                {"code": "not_reviewable",
                 "message": "Invited and plenary talks are not under review."},
                status=400,
            )
        abstracts.append(abstract)
    vote, _ = AbstractVote.objects.get_or_create(reviewer=reviewer)
    # Locked while it is counted, so two ballots sent at once cannot together
    # pass the limit. The ballot's limit, held here too and not only by the
    # review page.
    vote = AbstractVote.objects.select_for_update().get(pk=vote.pk)
    ballot = set(vote.voted_abstracts.values_list('id', flat=True)) | {a.id for a in abstracts}
    if event.max_votes and len(ballot) > event.max_votes:
        return api.create_response(
            request,
            {"code": "too_many_votes", "message": f"At most {event.max_votes} votes are allowed."},
            status=400,
        )
    vote.voted_abstracts.add(*abstracts)
    return {"code": "success", "message": "Votes submitted."}

USER_SEARCH_FIELDS = {
    'name': ['full_name', 'full_name_mi', 'korean_name'],
    'email': ['email'],
    'institute': ['institute__name_en', 'institute__name_ko'],
    'job_title': ['job_title'],
}


@api.get("/admin/users", response=UserPageSchema)
@ensure_staff
def get_all_users(request, offset: int = 0, limit: int = 50, search: str = "", field: str = "all",
                  not_registered_for: int = None, not_admin_of: int = None, order: str = ""):
    """Accounts, a page at a time, newest first - for the users table and for
    every account picker, which search here rather than holding them all.

    Staff only: an event admin never browses the site's accounts (see
    lookup_user_for_registration). The two exclusions drop accounts a picker
    cannot use - already registered for, or already admin of, that event.
    """
    users = (User.objects.select_related('institute')
             .annotate(full_name=full_name('first_name', 'middle_initial', 'last_name')[0],
                       full_name_mi=full_name('first_name', 'middle_initial', 'last_name')[1])
             .filter(search_q(search, field, USER_SEARCH_FIELDS))
             .order_by('-date_joined', '-id'))
    if not_registered_for is not None:
        users = users.exclude(attendee__event_id=not_registered_for)
    if not_admin_of is not None:
        users = users.exclude(admins__id=not_admin_of)
    name = full_name('first_name', 'middle_initial', 'last_name')[1]
    users = ordered(users, order, {
        'id': ['id'],
        'name': [text_sort(name)],
        'name_ko': [text_sort_or('korean_name', name)],
        'email': [text_sort('email')],
        'institute': [text_sort('institute__name_en')],
        'institute_ko': [text_sort_or('institute__name_ko', 'institute__name_en')],
        'joined': ['date_joined'],
        'active': ['is_active'],
        # As the table reads it: the primary address verified.
        'verified': [Exists(EmailAddress.objects.filter(user=OuterRef('pk'), primary=True, verified=True))],
    })
    page = page_of(users, offset, limit)
    prefetch_related_objects(page['items'], *user_prefetches())
    return page

@api.post("/admin/user/guest/add", response=UserSchema)
@ensure_staff
def add_guest_user(request, data: GuestUserCreateSchema):
    """
    Create a guest account for testing (staff only).

    The account is a normal, login-capable user, so it is deliberately never
    granted staff or superuser rights no matter what is posted. Its email is
    marked verified up front because the point is to exercise the app without
    round-tripping a real inbox.
    """
    email = (data.email or '').strip().lower()

    if not email or not validate_email_format(email):
        return api.create_response(
            request,
            {"code": "invalid_email", "message": "A valid email address is required."},
            status=400,
        )

    if not data.first_name.strip() or not data.last_name.strip():
        return api.create_response(
            request,
            {"code": "missing_name", "message": "First and last name are required."},
            status=400,
        )

    if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
        return api.create_response(
            request,
            {"code": "email_taken", "message": "An account with this email already exists."},
            status=400,
        )

    # A guest can log in like anyone else, so hold it to the same password rules.
    try:
        validate_password(data.password)
    except DjangoValidationError as e:
        return api.create_response(
            request,
            {"code": "weak_password", "message": " ".join(e.messages)},
            status=400,
        )

    institute = None
    if data.institute:
        try:
            institute = Institution.objects.get(id=data.institute)
        except Institution.DoesNotExist:
            return api.create_response(
                request,
                {"code": "institution_not_found", "message": "Institution not found."},
                status=400,
            )

    user = User.objects.create_user(
        username=email,
        email=email,
        password=data.password,
        first_name=data.first_name.strip(),
        last_name=data.last_name.strip(),
        korean_name=data.korean_name.strip(),
        nationality=data.nationality or 1,
        job_title=data.job_title.strip() or 'Guest',
        department=data.department.strip(),
        institute=institute,
        is_guest=True,
    )
    # Explicit rather than implied: a guest never gains elevated rights.
    user.is_staff = False
    user.is_superuser = False
    user.is_active = True
    user.save()

    EmailAddress.objects.update_or_create(
        user=user, email=email,
        defaults={'primary': True, 'verified': True},
    )

    logger.info(f"Guest user created by {request.user.id}: {email}")
    return user


@api.post("/admin/user/{user_id}/set-password", response=MessageSchema)
@ensure_staff
def set_guest_password(request, user_id: int, data: GuestPasswordSchema):
    """
    Set a guest account's password directly, without an email round-trip.

    Deliberately limited to guest accounts. Letting an admin silently rewrite
    any user's password would be an account-takeover path - including against a
    superuser - so real accounts keep the emailed reset flow.
    """
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "User not found."},
            status=404,
        )

    if not user.is_guest:
        logger.warning(
            f"Refused direct password set on non-guest user {user_id} by {request.user.id}"
        )
        return api.create_response(
            request,
            {"code": "not_a_guest",
             "message": "Only guest accounts can have their password set directly."},
            status=400,
        )

    try:
        validate_password(data.password, user=user)
    except DjangoValidationError as e:
        return api.create_response(
            request,
            {"code": "weak_password", "message": " ".join(e.messages)},
            status=400,
        )

    # Rotates the session auth hash, so any existing guest session is dropped.
    user.set_password(data.password)
    user.save()

    logger.info(f"Guest password set by {request.user.id} for {user.email}")
    return {"code": "success", "message": "Password updated."}


@api.post("/admin/user/{user_id}/toggle-active", response=MessageSchema)
@ensure_staff
def toggle_user_active(request, user_id: int):
    # Prevent users from deactivating themselves
    if request.user.id == user_id:
        return api.create_response(
            request,
            {"code": "self_action_denied", "message": "You cannot deactivate yourself."},
            status=400,
        )

    try:
        user = User.objects.get(id=user_id)
        user.is_active = not user.is_active
        user.save()
        status = "activated" if user.is_active else "deactivated"
        return {"code": "success", "message": f"User {status} successfully."}
    except User.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "User not found."},
            status=404,
        )

@api.post("/admin/user/{user_id}/toggle-verified", response=MessageSchema)
@ensure_staff
def toggle_user_verified(request, user_id: int):
    from allauth.account.models import EmailAddress
    try:
        user = User.objects.get(id=user_id)
        email_address = EmailAddress.objects.filter(user=user, primary=True).first()
        if email_address:
            email_address.verified = not email_address.verified
            email_address.save()
            status = "verified" if email_address.verified else "unverified"
            return {"code": "success", "message": f"User email {status} successfully."}
        else:
            return api.create_response(
                request,
                {"code": "not_found", "message": "Email address not found."},
                status=404,
            )
    except User.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "User not found."},
            status=404,
        )

@api.post("/admin/user/{user_id}/update", response=UserSchema)
@ensure_staff
def update_user_by_admin(request, user_id: int):
    try:
        user = User.objects.get(id=user_id)
        data = read_body(request)

        # Update user fields
        if "first_name" in data:
            user.first_name = data["first_name"]
        if "last_name" in data:
            user.last_name = data["last_name"]
        if "middle_initial" in data:
            user.middle_initial = data["middle_initial"]
        if "korean_name" in data:
            user.korean_name = data["korean_name"]
        if "nationality" in data:
            user.nationality = int(data["nationality"])
        if "institute" in data:
            institute_id = int(data["institute"]) if data["institute"] else None
            user.institute_id = institute_id
        if "department" in data:
            user.department = data["department"]
        if "job_title" in data:
            user.job_title = data["job_title"]
        if "disability" in data:
            user.disability = data["disability"]
        if "dietary" in data:
            user.dietary = data["dietary"]

        user.save()
        return user
    except User.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "User not found."},
            status=404,
        )

@api.post("/generate-verification-key", response=VerificationKeyResponseSchema, auth=None)
@rate_limit(max_requests=5, window_seconds=300)
def generate_verification_key(request, data: GenerateVerificationKeySchema):
    import secrets
    from datetime import timedelta
    from django.utils import timezone
    from allauth.account.models import EmailAddress
    from main.models import EmailVerificationKey

    email = data.email

    try:
        user = User.objects.get(email__iexact=email)
        email_address = EmailAddress.objects.filter(user=user, email__iexact=email).first()

        # If not found, try getting the primary email
        if not email_address:
            email_address = EmailAddress.objects.filter(user=user, primary=True).first()

        if email_address and not email_address.verified:
            # Generate random alphanumeric key
            verification_key = secrets.token_urlsafe(32)

            # Delete any existing keys for this email older than 1 hour
            one_hour_ago = timezone.now() - timedelta(hours=1)
            EmailVerificationKey.objects.filter(email=email, created_at__lt=one_hour_ago).delete()

            # Delete any existing keys for this email to prevent duplicates
            EmailVerificationKey.objects.filter(email=email).delete()

            # Store in database
            EmailVerificationKey.objects.create(
                email=email,
                verification_key=verification_key
            )

            return {"key": verification_key}
        else:
            # Email is verified or not found, return empty key
            return {"key": ""}
    except User.DoesNotExist:
        return {"key": ""}

@api.post("/resend-verification", response=MessageSchema, auth=None)
@rate_limit(max_requests=5, window_seconds=300)
def resend_verification_email(request, data: ResendVerificationSchema):
    from datetime import timedelta
    from django.utils import timezone
    from allauth.account.models import EmailAddress
    from allauth.account.utils import send_email_confirmation
    from main.models import EmailVerificationKey

    email = data.email
    verification_key = data.verification_key

    # Verify the key from database
    try:
        # Keys older than 1 hour are considered expired
        one_hour_ago = timezone.now() - timedelta(hours=1)
        key_record = EmailVerificationKey.objects.filter(
            email=email,
            verification_key=verification_key,
            created_at__gte=one_hour_ago
        ).first()

        if not key_record:
            return api.create_response(
                request,
                {"code": "invalid_key", "message": "Invalid or expired verification key."},
                status=401,
            )

        user = User.objects.get(email=email)
        email_address = EmailAddress.objects.filter(user=user, email=email).first()

        if email_address and not email_address.verified:
            # Use allauth's internal function to send verification email
            send_email_confirmation(request, user)

            # Delete the used key
            key_record.delete()

            return {"code": "success", "message": "Verification email sent successfully."}
        elif email_address and email_address.verified:
            # Clean up the key
            key_record.delete()
            return api.create_response(
                request,
                {"code": "already_verified", "message": "Email is already verified."},
                status=400,
            )
        else:
            return api.create_response(
                request,
                {"code": "not_found", "message": "Email address not found."},
                status=404,
            )
    except User.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "User not found."},
            status=404,
        )

@api.get("/event/{event_id}/eventadmins", response=List[UserSchema])
@ensure_event_staff
def get_event_admins(request, event_id: int):
    event = Event.objects.get(id=event_id)
    return event.admins.select_related('institute').prefetch_related(*user_prefetches())

@api.post("/event/{event_id}/eventadmin/add", response=MessageSchema)
@ensure_event_staff
def add_event_admin(request, event_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)
    user = User.objects.get(id=data["id"])
    if event.admins.filter(id=user.id).exists():
        return api.create_response(
            request,
            {"code": "already_admin", "message": "User is already an admin."},
            status=400,
        )
    event.admins.add(user)
    # Auto-set as main admin if this is the first admin
    if event.main_admin is None:
        event.main_admin = user
        event.save(update_fields=['main_admin'])
    return {"code": "success", "message": "Admin added."}

@api.post("/event/{event_id}/eventadmin/{admin_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_event_admin(request, event_id: int, admin_id: int):
    event = Event.objects.get(id=event_id)
    if event.created_by_id == admin_id:
        return api.create_response(
            request,
            {"code": "creator_admin", "message": "The admin who created the event cannot be removed."},
            status=400,
        )
    user = User.objects.get(id=admin_id)
    event.admins.remove(user)
    # If the deleted admin was the main admin, reassign to next available or clear
    if event.main_admin_id == admin_id:
        next_admin = event.admins.first()
        event.main_admin = next_admin
        event.save(update_fields=['main_admin'])
    return {"code": "success", "message": "Admin deleted."}

@api.post("/event/{event_id}/eventadmin/{admin_id}/set_main", response=MessageSchema)
@ensure_event_staff
def set_main_admin(request, event_id: int, admin_id: int):
    event = Event.objects.get(id=event_id)
    user = User.objects.get(id=admin_id)
    if not event.admins.filter(id=user.id).exists():
        return api.create_response(
            request,
            {"code": "not_admin", "message": "User is not an admin of this event."},
            status=400,
        )
    # Toggle: unset if already main admin, otherwise set
    if event.main_admin_id == admin_id:
        event.main_admin = None
    else:
        event.main_admin = user
    event.save(update_fields=['main_admin'])
    return {"code": "success", "message": "Main admin updated."}

def _organizer_fields(data):
    """Normalise organizer input: an organization hosts under its own name, so
    it carries no affiliation. Dropping it here keeps a stale value from
    reappearing when an existing person is switched to an organization."""
    organizer_type = data.get("organizer_type", Organizer.PERSON)
    if organizer_type not in dict(Organizer.TYPE_CHOICES):
        organizer_type = Organizer.PERSON
    if organizer_type == Organizer.ORGANIZATION:
        return organizer_type, "", ""
    return organizer_type, data.get("affiliation", ""), data.get("affiliation_ko", "")


@api.get("/event/{event_id}/organizers", response=List[OrganizerSchema])
@ensure_event_staff
def get_organizers(request, event_id: int):
    event = Event.objects.get(id=event_id)
    return event.organizer_set.all()

@api.post("/event/{event_id}/organizer/add", response=MessageSchema)
@ensure_event_staff
def add_organizer(request, event_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)

    if not data.get("name"):
        return api.create_response(
            request,
            {"code": "missing_fields", "message": "Name is required."},
            status=400,
        )

    organizer_type, affiliation, affiliation_ko = _organizer_fields(data)

    max_order = event.organizer_set.aggregate(Max('order'))['order__max'] or -1
    Organizer.objects.create(
        event=event,
        organizer_type=organizer_type,
        name=data["name"],
        korean_name=data.get("korean_name", ""),
        email=data.get("email", ""),
        affiliation=affiliation,
        affiliation_ko=affiliation_ko,
        order=max_order + 1,
    )
    return {"code": "success", "message": "Organizer added."}

@api.post("/event/{event_id}/organizer/{organizer_id}/update", response=MessageSchema)
@ensure_event_staff
def update_organizer(request, event_id: int, organizer_id: int):
    event = Event.objects.get(id=event_id)
    organizer = event.organizer_set.get(id=organizer_id)
    data = read_body(request)
    organizer_type, affiliation, affiliation_ko = _organizer_fields(data)
    organizer.organizer_type = organizer_type
    organizer.name = data["name"]
    organizer.korean_name = data.get("korean_name", "")
    organizer.email = data.get("email", "")
    organizer.affiliation = affiliation
    organizer.affiliation_ko = affiliation_ko
    organizer.save()
    return {"code": "success", "message": "Organizer updated."}

@api.post("/event/{event_id}/organizer/{organizer_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_organizer(request, event_id: int, organizer_id: int):
    event = Event.objects.get(id=event_id)
    organizer = event.organizer_set.get(id=organizer_id)
    organizer.delete()
    return {"code": "success", "message": "Organizer deleted."}

@api.post("/event/{event_id}/organizers/reorder", response=MessageSchema)
@ensure_event_staff
def reorder_organizers(request, event_id: int):
    data = read_body(request)
    event = Event.objects.get(id=event_id)
    order = data.get("order", [])
    for idx, org_id in enumerate(order):
        event.organizer_set.filter(id=org_id).update(order=idx)
    return {"code": "success", "message": "Organizers order updated."}

@api.get("/event/{event_id}/email_templates", response=dict[str, EmailTemplateSchema | None])
@ensure_event_staff
def get_email_templates(request, event_id: int):
    event = Event.objects.get(id=event_id)
    rtn = {
        "registration": event.email_template_registration,
        "abstract": event.email_template_abstract_submission,
        "certificate": event.email_template_certificate,
        "invitation": ensure_invitation_template(event),
        "receipt": ensure_receipt_template(event),
    }
    return rtn

@api.get("/event/{event_id}/onsite/verify", auth=None)
@rate_limit(max_requests=20, window_seconds=60)
def verify_onsite_code(request, event_id: int, code: str = ""):
    try:
        event = Event.objects.get(id=event_id)
    except Event.DoesNotExist:
        return api.create_response(request, {"code": "not_found", "message": "Event not found."}, status=404)
    if not event.onsite_code or code.strip().upper() != event.onsite_code:
        return api.create_response(request, {"code": "invalid_code", "message": "Invalid code."}, status=403)
    return {"code": "success", "message": "Valid code."}

@api.post("/event/{event_id}/onsite", auth=None)
@rate_limit(max_requests=20, window_seconds=60)
def register_on_site(request, event_id: int):
    from zoneinfo import ZoneInfo
    event = Event.objects.get(id=event_id)

    tz = ZoneInfo(BusinessSettings.get_instance().timezone)
    today = datetime.now(tz).date()
    if today < event.start_date or today > event.end_date:
        return api.create_response(
            request,
            {"code": "not_available", "message": "On-site registration is only available during the event."},
            status=400,
        )

    data = read_body(request)

    # Validate onsite code
    code = data.get("code", "").strip().upper()
    if not event.onsite_code or code != event.onsite_code:
        return api.create_response(
            request,
            {"code": "invalid_code", "message": "Invalid onsite registration code."},
            status=403,
        )

    email = data.get("email", "").strip()
    if not email:
        return api.create_response(
            request,
            {"code": "email_required", "message": "Email is required."},
            status=400,
        )

    # Only accept a category the event actually offers, so a walk-in cannot
    # claim a cheaper one the organisers have not enabled.
    category = event.category_by_id(data.get("category"))
    if category is None:
        category = event.active_categories[0] if event.active_categories else None

    oa = OnSiteAttendee.objects.create(
        event=event,
        name=data.get("name"),
        email=email,
        institute=data.get("institute", ""),
        job_title=data.get("job_title", ""),
        category=category,
    )

    # With an on-site fee the record is held unpaid: the walk-in is registered
    # in the system but the registration is not complete until staff take
    # payment at the desk and confirm them.
    fee = oa.registration_fee
    return {
        "code": "success",
        "message": "Successfully registered on-site.",
        "id": oa.id,
        "onsiteattendee_nametag_id": oa.onsiteattendee_nametag_id,
        "payment_required": fee > 0,
        "fee": fee,
    }

ONSITE_SEARCH_FIELDS = {
    'name': ['name'],
    'email': ['email'],
    'institute': ['institute'],
    'category': ['category__name', 'category__name_ko'],
    'job_title': ['job_title'],
    'id': ['nametag_text'],
}


ONSITE_SORTS = {
    'id': ['onsiteattendee_nametag_id'],
    'confirmed': ['is_confirmed'],
    'name': [text_sort('name')],
    'category': [text_sort('category__name')],
    'category_ko': [text_sort_or('category__name_ko', 'category__name')],
    'email': [text_sort('email')],
    'institute': [text_sort('institute')],
    'job_title': [text_sort('job_title')],
}


def filtered_onsite(event, search='', field='all', ids='', confirmed=None, has_completed_payment=None):
    # Their latest completed desk payment, for the row's receipt icons -
    # read in the same query as the rows.
    paid_at_desk = (PaymentHistory.objects.filter(onsite_attendee=OuterRef('pk'), status='completed')
                    .order_by('-created_at', '-id'))
    onsite = (event.onsite_attendees.select_related('category', 'event')
              .annotate(nametag_text=Cast('onsiteattendee_nametag_id', CharField()),
                        receipt_payment_id=Subquery(paid_at_desk.values('id')[:1]),
                        receipt_token=Subquery(paid_at_desk.values('receipt_token')[:1]))
              .filter(search_q(search, field, ONSITE_SEARCH_FIELDS)))
    if ids:
        onsite = onsite.filter(id__in=parse_ids(ids))
    if confirmed is not None:
        onsite = onsite.filter(is_confirmed=confirmed)
    if has_completed_payment is not None:
        # The payment form's walk-in picker: who has no payment recorded yet.
        paid = Exists(PaymentHistory.objects.filter(onsite_attendee=OuterRef('pk'), status='completed'))
        onsite = onsite.filter(paid if has_completed_payment else ~paid)
    return onsite.order_by('id')


@api.get("/event/{event_id}/onsite", response=OnSiteAttendeePageSchema)
@ensure_event_staff
def get_on_site_attendees(request, event_id: int, search: str = '', field: str = 'all',
                          offset: int = 0, limit: int = 10, ids: str = '',
                          has_completed_payment: bool = None, order: str = ''):
    """A page of the event's walk-ins. `counts.all` is every walk-in, whatever
    the search - the headcount above the table."""
    event = Event.objects.get(id=event_id)
    onsite = ordered(filtered_onsite(event, search, field, ids, has_completed_payment=has_completed_payment),
                     order, ONSITE_SORTS)
    everyone = event.onsite_attendees.count()
    # Just the list, unsearched: its total is the headcount already taken.
    total = everyone if not search.strip() and not ids and has_completed_payment is None else None
    return page_of(onsite, offset, limit, total=total, counts={'all': everyone})


@api.get("/event/{event_id}/onsite/export", response=List[OnSiteAttendeeSchema])
@ensure_event_staff
def export_on_site_attendees(request, event_id: int, search: str = '', field: str = 'all',
                             ids: str = '', confirmed: bool = None, order: str = ''):
    """Every walk-in matching the same filters, unpaged - for the export,
    email to all, certificates and name tags."""
    event = Event.objects.get(id=event_id)
    return list(ordered(filtered_onsite(event, search, field, ids, confirmed), order, ONSITE_SORTS))

@api.post("/event/{event_id}/onsite/add", response=MessageSchema)
@ensure_event_staff
def add_on_site_attendee(request, event_id: int):
    """An event admin enters a walk-in by hand - at the desk, or afterwards
    from a paper list. Unlike the public form it needs no on-site code and is
    open outside the event's dates; any of the event's categories may be
    given, retired ones included, as an admin moving a registration may."""
    event = Event.objects.get(id=event_id)
    data = read_body(request)
    name = str(data.get("name") or "").strip()
    email = str(data.get("email") or "").strip()
    if not name:
        return api.create_response(
            request, {"code": "name_required", "message": "Name is required."}, status=400)
    if not email:
        return api.create_response(
            request, {"code": "email_required", "message": "Email is required."}, status=400)
    category = None
    if data.get("category") not in (None, ""):
        try:
            category = event.registration_categories.get(id=whole_number(data["category"]))
        except RegistrationCategory.DoesNotExist:
            return api.create_response(
                request, {"code": "invalid_category", "message": "Invalid registration category"}, status=400)
    oa = OnSiteAttendee.objects.create(
        event=event,
        name=name,
        email=email,
        institute=str(data.get("institute") or "").strip(),
        job_title=str(data.get("job_title") or "").strip(),
        category=category,
        # Ticked when they are already through the desk - paid, or nothing
        # to pay.
        is_confirmed=bool(data.get("is_confirmed", False)),
    )
    return {"code": "success", "message": f"On-site attendee {oa.onsiteattendee_nametag_id} added."}


@api.post("/event/{event_id}/onsite/{onsite_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_on_site_attendee(request, event_id: int, onsite_id: int):
    event = Event.objects.get(id=event_id)
    oa = OnSiteAttendee.objects.get(id=onsite_id, event=event)
    oa.delete()
    return {"code": "success", "message": "On-site attendee deleted."}

@api.post("/event/{event_id}/onsite/{onsite_id}/update", response=MessageSchema)
@ensure_event_staff
def update_on_site_attendee(request, event_id: int, onsite_id: int):
    event = Event.objects.get(id=event_id)
    oa = OnSiteAttendee.objects.get(id=onsite_id, event=event)
    data = read_body(request)

    if "is_confirmed" in data:
        oa.is_confirmed = data.get("is_confirmed", False)

    if "name" in data or "email" in data or "institute" in data or "job_title" in data:
        email = data.get("email", "").strip()
        if not email:
            return api.create_response(
                request,
                {"code": "email_required", "message": "Email is required."},
                status=400,
            )
        oa.name = data.get("name")
        oa.email = email
        # Kept as typed, as the public form keeps it. It used to be added to
        # the institutions list too, under its English name whatever the
        # language - a Korean one included, which that list now refuses.
        oa.institute = data.get("institute", "")

        oa.job_title = data.get("job_title")

    oa.save()
    return {"code": "success", "message": "On-site attendee updated."}

@api.get("/business-settings", response=BusinessSettingsSchema, auth=None)
def get_business_settings(request):
    """Get business settings for receipts (public endpoint)."""
    settings = BusinessSettings.get_instance()
    return {
        'business_name': settings.business_name,
        'business_registration_number': settings.business_registration_number,
        'address': settings.address,
        'representative': settings.representative,
        'phone': settings.phone,
        'email': settings.email,
        'timezone': settings.timezone,
        'business_name_en': settings.business_name_en,
        'address_en': settings.address_en,
        'representative_en': settings.representative_en,
    }

@api.post("/admin/business-settings", response=BusinessSettingsSchema)
@ensure_staff
def update_business_settings(request, data: BusinessSettingsUpdateSchema):
    """Update business settings (admin only)."""
    settings = BusinessSettings.get_instance()
    settings.business_name = data.business_name
    settings.business_registration_number = data.business_registration_number
    settings.address = data.address
    settings.representative = data.representative
    settings.phone = data.phone
    settings.email = data.email
    settings.timezone = data.timezone
    settings.business_name_en = data.business_name_en
    settings.address_en = data.address_en
    settings.representative_en = data.representative_en
    settings.save()
    return {
        'business_name': settings.business_name,
        'business_registration_number': settings.business_registration_number,
        'address': settings.address,
        'representative': settings.representative,
        'phone': settings.phone,
        'email': settings.email,
        'timezone': settings.timezone,
        'business_name_en': settings.business_name_en,
        'address_en': settings.address_en,
        'representative_en': settings.representative_en,
    }


# ===== Account Settings (Global Admin) =====

@api.get("/admin/account-settings", response=AccountSettingsSchema)
@ensure_staff
def get_account_settings(request):
    """Get account and data retention settings (admin only)."""
    account_settings = AccountSettings.get_instance()
    return {
        'account_deletion_period': account_settings.account_deletion_period,
        'account_warning_period': account_settings.account_warning_period,
        'attendee_retention_years': account_settings.attendee_retention_years,
        'payment_retention_years': account_settings.payment_retention_years,
        'minimum_retention_years': AccountSettings.MINIMUM_RETENTION_YEARS,
    }


@api.post("/admin/account-settings", response=AccountSettingsSchema)
@ensure_staff
def update_account_settings(request, data: AccountSettingsUpdateSchema):
    """Update account and data retention settings (admin only)."""
    account_settings = AccountSettings.get_instance()
    account_settings.account_deletion_period = data.account_deletion_period
    account_settings.account_warning_period = data.account_warning_period
    account_settings.attendee_retention_years = data.attendee_retention_years
    account_settings.payment_retention_years = data.payment_retention_years
    account_settings.save()  # save() enforces minimum retention years
    return {
        'account_deletion_period': account_settings.account_deletion_period,
        'account_warning_period': account_settings.account_warning_period,
        'attendee_retention_years': account_settings.attendee_retention_years,
        'payment_retention_years': account_settings.payment_retention_years,
        'minimum_retention_years': AccountSettings.MINIMUM_RETENTION_YEARS,
    }


# ===== Site Settings (Global Admin) =====

@api.get("/site-settings", response=SiteSettingsSchema, auth=None)
def get_site_settings(request):
    """Get site settings for meta tags (public endpoint)."""
    settings = SiteSettings.get_instance()
    return {
        'site_name': settings.site_name,
        'site_description': settings.site_description,
        'site_keywords': settings.site_keywords,
    }


@api.post("/admin/site-settings", response=SiteSettingsSchema)
@ensure_staff
def update_site_settings(request, data: SiteSettingsUpdateSchema):
    """Update site settings (admin only)."""
    settings = SiteSettings.get_instance()
    settings.site_name = data.site_name
    settings.site_description = data.site_description
    settings.site_keywords = data.site_keywords
    settings.save()
    return {
        'site_name': settings.site_name,
        'site_description': settings.site_description,
        'site_keywords': settings.site_keywords,
    }


# ===== Payment Settings (Global Admin) =====

@api.get("/payment-settings", response=PaymentSettingsSchema, auth=None)
def get_payment_settings(request):
    """Get the configured payment providers (public: the registration page
    needs to know which payment options to offer)."""
    settings = PaymentSettings.get_instance()
    return {
        'domestic_provider': settings.domestic_provider,
        'international_provider': settings.international_provider,
    }


@api.post("/admin/payment-settings", response=PaymentSettingsSchema)
@ensure_staff
def update_payment_settings(request, data: PaymentSettingsUpdateSchema):
    """Update the payment providers (admin only). One provider per category."""
    valid_domestic = [c[0] for c in PaymentSettings.DOMESTIC_CHOICES]
    valid_international = [c[0] for c in PaymentSettings.INTERNATIONAL_CHOICES]

    if data.domestic_provider not in valid_domestic:
        return api.create_response(
            request,
            {"code": "invalid_provider", "message": "Invalid domestic payment provider."},
            status=400,
        )
    if data.international_provider not in valid_international:
        return api.create_response(
            request,
            {"code": "invalid_provider", "message": "Invalid international payment provider."},
            status=400,
        )

    settings = PaymentSettings.get_instance()
    settings.domestic_provider = data.domestic_provider
    settings.international_provider = data.international_provider
    settings.save()

    logger.info(
        f"Payment providers updated: domestic={settings.domestic_provider}, "
        f"international={settings.international_provider}"
    )

    return {
        'domestic_provider': settings.domestic_provider,
        'international_provider': settings.international_provider,
    }


def ensure_provider_enabled(request, provider):
    """Reject payments through a provider the admin has not selected.

    Without this the setting would only hide a button, leaving the other
    gateways fully usable by anyone posting to their endpoints directly.
    """
    if PaymentSettings.get_instance().is_enabled(provider):
        return None
    logger.warning(f"Payment attempt via disabled provider: {provider}")
    return api.create_response(
        request,
        {"code": "provider_disabled", "message": "This payment method is not available."},
        status=400,
    )


# ===== Event Payment Management (Event Admin) =====

def payment_row(payment, zone):
    """One payment as the admin table shows it, manual-entry details included;
    dates and times in `zone`, the business's (business_zone)."""
    # Get manual transaction details if exists
    manual_payment_type = ''
    supply_amount = 0
    vat = 0
    card_type = ''
    card_number = ''
    approval_number = ''
    installment = ''
    transaction_datetime = ''
    transaction_description = ''

    if hasattr(payment, 'manual_transaction') and payment.manual_transaction:
        mt = payment.manual_transaction
        manual_payment_type = mt.payment_type
        supply_amount = mt.supply_amount
        vat = mt.vat
        card_type = mt.card_type
        card_number = mt.card_number
        approval_number = mt.approval_number
        installment = mt.installment
        if mt.transaction_datetime:
            transaction_datetime = mt.transaction_datetime.astimezone(zone).strftime('%Y-%m-%d %H:%M:%S')
        transaction_description = mt.transaction_description

    return {
        'id': payment.id,
        'number': payment.toss_order_id or str(payment.id),
        'checkout_date': payment.created_at.astimezone(zone).strftime('%Y-%m-%d'),
        'paid_at': payment.created_at.astimezone(zone).strftime('%Y-%m-%dT%H:%M'),
        'amount': payment.amount,
        'status': payment.status,
        'payment_type': payment.payment_type,
        'provider': payment.provider,
        'manual_payment_type': manual_payment_type,
        'note': payment.note,
        'attendee_id': payment.attendee_id,
        'onsite_attendee_id': payment.onsite_attendee_id,
        'receipt_token': payment.receipt_token or '',
        'is_desk': is_desk_payment(payment),
        'attendee_name': payment.attendee_name,
        'attendee_name_ko': payment.attendee_korean_name or '',
        'attendee_email': payment.attendee_email or '',
        'attendee_institute': payment.attendee_institute or '',
        'attendee_institute_ko': payment.attendee_institute_ko or '',
        'supply_amount': supply_amount,
        'vat': vat,
        'card_type': card_type,
        'card_number': card_number,
        'approval_number': approval_number,
        'installment': installment,
        'transaction_datetime': transaction_datetime,
        'transaction_description': transaction_description,
    }


PAYMENT_SEARCH_FIELDS = {
    'name': ['payer_name', 'payer_name_mi', 'attendee_korean_name'],
    'email': ['attendee_email'],
    'institute': ['attendee_institute', 'attendee_institute_ko'],
    'number': ['shown_number'],
}


# Over filtered_payments' annotations: the number as shown, the payer's name.
PAYMENT_SORTS = {
    'number': ['shown_number'],
    'date': ['created_at'],
    # attendee_name: the English name, or the Korean where there is none.
    'payer': [text_sort_or('payer_name_mi', 'attendee_korean_name')],
    'payer_ko': [text_sort_or('attendee_korean_name', 'payer_name_mi')],
    'type': ['payment_type', text_sort('manual_transaction__payment_type')],
    'amount': ['amount'],
    'status': ['status'],
    'note': [text_sort('note')],
}


def filtered_payments(event, search='', field='all', status=''):
    query = search_q(search, field, PAYMENT_SEARCH_FIELDS)
    # The number as the table shows it is "#" before it; typed with the "#",
    # it still matches.
    number = search.strip()
    if number.startswith('#') and number.lstrip('#') and field in ('all', 'number'):
        query |= Q(shown_number__icontains=number.lstrip('#'))
    name, name_with_initial = full_name('attendee_first_name', 'attendee_middle_initial', 'attendee_last_name')
    # payment_row's `number` - the order id, or the row id without one -
    # padded to six digits as the table renders it, so a search finds what
    # is on screen (#000123), and only that.
    number_text = Coalesce(NullIf('toss_order_id', Value('')), Cast('id', CharField()))
    payments = (PaymentHistory.objects.filter(event=event).select_related('manual_transaction')
                .annotate(payer_name=name, payer_name_mi=name_with_initial,
                          number_text=number_text, number_length=Length(number_text))
                .annotate(shown_number=Case(
                    When(number_length__lt=6, then=LPad('number_text', 6, Value('0'))),
                    default='number_text'))
                .filter(query))
    if status:
        payments = payments.filter(status=status)
    return payments.order_by('-created_at', '-id')


@api.get("/event/{event_id}/payments", response=EventPaymentPageSchema)
@ensure_event_staff
def get_event_payments(request, event_id: int, search: str = '', field: str = 'all', status: str = '',
                       offset: int = 0, limit: int = 10, order: str = ''):
    """A page of the event's payments, newest first (event admin only).

    `summary` is the whole event's figures, whatever the search: how many
    payments there are, and the count and sum of the completed and the
    cancelled ones - the cards above the table.
    """
    event = Event.objects.get(id=event_id)
    totals = PaymentHistory.objects.filter(event=event).aggregate(
        count_all=Count('id'),
        count_completed=Count('id', filter=Q(status='completed')),
        total_completed=Sum('amount', filter=Q(status='completed')),
        count_cancelled=Count('id', filter=Q(status='cancelled')),
        total_cancelled=Sum('amount', filter=Q(status='cancelled')),
    )
    summary = {key: value or 0 for key, value in totals.items()}
    page = page_of(ordered(filtered_payments(event, search, field, status), order, PAYMENT_SORTS),
                   offset, limit, summary=summary)
    zone = business_zone()
    page['items'] = [payment_row(p, zone) for p in page['items']]
    return page


@api.get("/event/{event_id}/payments/export", response=List[EventPaymentSchema])
@ensure_event_staff
def export_event_payments(request, event_id: int, search: str = '', field: str = 'all', status: str = '',
                          order: str = ''):
    """Every payment matching the same filters, unpaged - for the CSV export."""
    event = Event.objects.get(id=event_id)
    zone = business_zone()
    return [payment_row(p, zone) for p in ordered(filtered_payments(event, search, field, status), order, PAYMENT_SORTS)]


@api.post("/event/{event_id}/payment/add", response=MessageSchema)
@ensure_event_staff
def create_event_payment(request, event_id: int, data: PaymentCreateSchema):
    """Record a payment taken outside the gateways (event admin only): for a
    registration still unpaid, or for a walk-in who paid at the desk by card
    or cash."""
    event = Event.objects.get(id=event_id)

    if (data.attendee_id is None) == (data.onsite_attendee_id is None):
        return api.create_response(
            request,
            {"code": "attendee_required", "message": "Choose one registration or walk-in."},
            status=400,
        )

    # Validate the payer exists and belongs to this event
    attendee = onsite = None
    try:
        if data.attendee_id is not None:
            attendee = Attendee.objects.get(id=data.attendee_id, event=event)
        else:
            onsite = OnSiteAttendee.objects.get(id=data.onsite_attendee_id, event=event)
    except (Attendee.DoesNotExist, OnSiteAttendee.DoesNotExist):
        return api.create_response(
            request,
            {"code": "attendee_not_found", "message": "Attendee not found."},
            status=404,
        )

    # Check if they already have a completed payment
    paid = PaymentHistory.objects.filter(status='completed')
    if (paid.filter(attendee=attendee) if attendee else paid.filter(onsite_attendee=onsite)).exists():
        return api.create_response(
            request,
            {"code": "payment_exists", "message": "This attendee already has a completed payment."},
            status=400,
        )

    # Validate payment type
    if data.payment_type not in ['card', 'transfer', 'cash']:
        return api.create_response(
            request,
            {"code": "invalid_payment_type", "message": "Invalid payment type."},
            status=400,
        )

    # Times typed in the form, in the business's timezone. When a walk-in
    # paid may be given (entered afterwards, from the desk's slips).
    zone = business_zone()
    try:
        paid_at = parse_local_datetime(data.paid_at, zone) if onsite else None
        transferred_at = parse_local_datetime(data.transaction_datetime, zone)
    except ValueError:
        return api.create_response(
            request, {"code": "invalid_datetime", "message": "Invalid date and time."}, status=400)

    # Create payment with "직접입력" as the main payment type
    payment = PaymentHistory(
        attendee=attendee,
        onsite_attendee=onsite,
        # Money taken at the desk: the admin's own record (is_desk_payment).
        is_desk=bool(onsite),
        event=event,
        amount=data.amount,
        status='completed',
        provider='manual',
        payment_type='직접입력',
        note=data.note,
        toss_order_id=data.order_id,
    )
    if attendee:
        payment.copy_attendee_info(attendee)
    else:
        payment.copy_onsite_info(onsite)
    payment.copy_event_info(event)
    payment.save()
    if paid_at:
        # created_at stamps itself on the first save; this is when it was paid.
        payment.created_at = paid_at
        payment.save(update_fields=['created_at'])

    # Taking a walk-in's money at the desk is what confirming them means
    # where the event charges on site - so recording it confirms them.
    if onsite and not onsite.is_confirmed:
        onsite.is_confirmed = True
        onsite.save(update_fields=['is_confirmed'])

    # Create ManualTransaction with actual payment details
    manual_tx = ManualTransaction(
        payment=payment,
        payment_type=data.payment_type,
        supply_amount=data.supply_amount,
        vat=data.vat,
    )
    if data.payment_type == 'card':
        manual_tx.card_type = data.card_type
        manual_tx.card_number = data.card_number
        manual_tx.approval_number = data.approval_number
        manual_tx.installment = data.installment
    elif data.payment_type == 'transfer':
        manual_tx.transaction_datetime = transferred_at
        manual_tx.transaction_description = data.transaction_description
    manual_tx.save()

    # The walk-in's receipt goes to them at once, once this commits.
    if onsite:
        send_receipt_email(payment, event)

    return {"code": "success", "message": "Payment created successfully."}


def desk_payment_or_error(request, event, payment_id):
    """(payment, None) for a walk-in's desk payment on `event`, else
    (None, the error response) - only those are edited or deleted outright;
    a gateway's payment is cancelled, which refunds it."""
    payment = (PaymentHistory.objects.select_related('manual_transaction')
               .filter(id=payment_id, event=event).first())
    if payment is None:
        return None, api.create_response(
            request, {"code": "payment_not_found", "message": "Payment not found."}, status=404)
    if not is_desk_payment(payment):
        return None, api.create_response(
            request, {"code": "not_desk_payment", "message": "Only a desk payment can be changed this way."},
            status=400)
    return payment, None


@api.post("/event/{event_id}/payment/{payment_id}/update", response=MessageSchema)
@ensure_event_staff
def update_desk_payment(request, event_id: int, payment_id: int, data: PaymentUpdateSchema):
    """Correct a walk-in's desk payment as entered - the amount actually
    taken, how, when - so its receipt says what happened. The receipt link
    and the walk-in stay as they were."""
    event = Event.objects.get(id=event_id)
    payment, error = desk_payment_or_error(request, event, payment_id)
    if error:
        return error
    if data.payment_type not in ('card', 'transfer', 'cash'):
        return api.create_response(
            request, {"code": "invalid_payment_type", "message": "Invalid payment type."}, status=400)
    if data.amount < 0:
        return api.create_response(
            request, {"code": "negative_amount", "message": "The amount cannot be negative."}, status=400)
    zone = business_zone()
    try:
        paid_at = parse_local_datetime(data.paid_at, zone)
        transferred_at = parse_local_datetime(data.transaction_datetime, zone)
    except ValueError:
        return api.create_response(
            request, {"code": "invalid_datetime", "message": "Invalid date and time."}, status=400)
    payment.amount = data.amount
    payment.note = data.note
    if paid_at:
        payment.created_at = paid_at
    payment.save(update_fields=['amount', 'note', 'created_at'])
    tx, _ = ManualTransaction.objects.get_or_create(payment=payment, defaults={'payment_type': data.payment_type})
    tx.payment_type = data.payment_type
    tx.supply_amount = data.supply_amount
    tx.vat = data.vat
    # Only the chosen method's details are kept; switching from card to
    # cash drops the card's.
    card = data.payment_type == 'card'
    tx.card_type = data.card_type if card else ''
    tx.card_number = data.card_number if card else ''
    tx.approval_number = data.approval_number if card else ''
    tx.installment = data.installment if card else 'single'
    transfer = data.payment_type == 'transfer'
    tx.transaction_datetime = transferred_at if transfer else None
    tx.transaction_description = data.transaction_description if transfer else ''
    tx.save()
    return {"code": "success", "message": "Payment updated."}


@api.post("/event/{event_id}/payment/{payment_id}/delete", response=MessageSchema)
@ensure_event_staff
def delete_desk_payment(request, event_id: int, payment_id: int):
    """Delete a walk-in's desk payment entered by mistake. Its receipt link
    stops working; the walk-in stays registered (and confirmed, if they
    were), and can be paid for again."""
    event = Event.objects.get(id=event_id)
    payment, error = desk_payment_or_error(request, event, payment_id)
    if error:
        return error
    payment.delete()
    return {"code": "success", "message": "Payment deleted."}


@api.post("/event/{event_id}/payment/{payment_id}/receipt/send", response=MessageSchema)
@ensure_event_staff
def send_payment_receipt(request, event_id: int, payment_id: int):
    """Send a walk-in their receipt (again), from the payments tab or their
    row on the on-site tab - one recorded before receipts were sent, say, or
    to an address since corrected. Registrants see theirs from their own account, so only desk
    payments carry a receipt link."""
    event = Event.objects.get(id=event_id)
    payment = (PaymentHistory.objects.select_related('attendee__user', 'onsite_attendee')
               .filter(id=payment_id, event=event).first())
    if payment is None:
        return api.create_response(
            request, {"code": "payment_not_found", "message": "Payment not found."}, status=404)
    # A refunded payment's receipt says so, but the email says it was received.
    if payment.status != 'completed':
        return api.create_response(
            request, {"code": "payment_not_completed", "message": "Only a completed payment's receipt can be sent."},
            status=400)
    if not send_receipt_email(payment, event):
        return api.create_response(
            request, {"code": "no_email", "message": "No email address is recorded for this payment."}, status=400)
    return {"code": "success", "message": "Receipt sent."}


@api.post("/event/{event_id}/payment/{payment_id}/cancel", response=MessageSchema)
@ensure_event_staff
def cancel_event_payment(request, event_id: int, payment_id: int, data: PaymentCancelSchema):
    """Cancel a payment (event admin only). If paid via Toss, cancels with Toss API."""
    event = Event.objects.get(id=event_id)

    try:
        payment = PaymentHistory.objects.get(id=payment_id, event=event)
    except PaymentHistory.DoesNotExist:
        return api.create_response(
            request,
            {"code": "payment_not_found", "message": "Payment not found."},
            status=404,
        )

    if payment.status == 'cancelled':
        return api.create_response(
            request,
            {"code": "already_cancelled", "message": "Payment is already cancelled."},
            status=400,
        )

    # Cancel with the gateway that took the money. Records created before the
    # provider field existed default to 'toss', which matches how they were
    # handled previously.
    if payment.provider == 'nicepay' and payment.toss_payment_key:
        try:
            result = nicepay.cancel(
                tid=payment.toss_payment_key,
                moid=payment.toss_order_id,
                cancel_amount=payment.amount,
                reason=data.cancel_reason,
            )
            if nicepay.is_already_cancelled(result):
                # Cancelled directly in NicePay's web manager. The refund is
                # already done, so only our record is out of date.
                logger.warning(
                    f"NicePay payment {payment.id} was already cancelled at the "
                    f"gateway (tid={payment.toss_payment_key}); marking the "
                    f"record cancelled."
                )
        except nicepay.NicePayError as e:
            return api.create_response(
                request,
                {"code": e.code, "message": e.message},
                status=500 if e.code in ('config_error', 'api_error') else 400,
            )
    elif payment.provider == 'paypal':
        # PayPal refunds are not automated; the record is marked cancelled here
        # and the refund must be issued from the PayPal dashboard.
        logger.warning(
            f"PayPal payment {payment.id} marked cancelled locally; "
            f"refund must be issued in PayPal (capture={payment.toss_payment_key})"
        )
    elif payment.provider == 'toss' and payment.toss_payment_key:
        if not settings.TOSS_SECRET_KEY:
            return api.create_response(
                request,
                {"code": "config_error", "message": "Payment service is not configured."},
                status=500,
            )

        auth_string = base64.b64encode(f"{settings.TOSS_SECRET_KEY}:".encode()).decode()

        try:
            response = requests.post(
                f"{settings.TOSS_API_URL}/payments/{payment.toss_payment_key}/cancel",
                headers={
                    "Authorization": f"Basic {auth_string}",
                    "Content-Type": "application/json",
                },
                json={"cancelReason": data.cancel_reason},
                timeout=30,
            )
        except requests.RequestException as e:
            logger.error(f"Toss API request failed: {e}")
            return api.create_response(
                request,
                {"code": "api_error", "message": "Failed to connect to payment service."},
                status=500,
            )

        if not response.ok:
            error_data = response.json()
            logger.error(f"Toss payment cancellation failed: {error_data}")
            return api.create_response(
                request,
                {
                    "code": error_data.get("code", "cancel_failed"),
                    "message": error_data.get("message", "Payment cancellation failed."),
                },
                status=400,
            )

        # Toss cancellation successful
        toss_response = response.json()
        logger.info(f"Toss payment cancelled: payment_key={payment.toss_payment_key}, status={toss_response.get('status')}")

    payment.status = 'cancelled'
    payment.save()

    return {"code": "success", "message": "Payment cancelled successfully."}


@api.post("/event/{event_id}/payment/{payment_id}/note", response=MessageSchema)
@ensure_event_staff
def update_payment_note(request, event_id: int, payment_id: int, data: PaymentNoteUpdateSchema):
    """Update payment note (event admin only)."""
    event = Event.objects.get(id=event_id)

    try:
        payment = PaymentHistory.objects.get(id=payment_id, event=event)
    except PaymentHistory.DoesNotExist:
        return api.create_response(
            request,
            {"code": "payment_not_found", "message": "Payment not found."},
            status=404,
        )

    payment.note = data.note
    payment.save()

    return {"code": "success", "message": "Payment note updated successfully."}


@api.post("/payment/confirm")
def confirm_toss_payment(request, data: TossPaymentConfirmSchema):
    """
    Confirm a Toss payment after successful authorization.
    Called from the payment success callback page.
    The attendee should already be registered with pending payment status.
    """
    disabled = ensure_provider_enabled(request, 'toss')
    if disabled:
        return disabled

    # Validate secret key is configured
    if not settings.TOSS_SECRET_KEY:
        logger.error("TOSS_SECRET_KEY is not configured")
        return api.create_response(
            request,
            {"code": "config_error", "message": "Payment service is not configured."},
            status=500,
        )

    # Get event by ID
    try:
        event = Event.objects.get(id=data.eventId)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "event_not_found", "message": "Event not found."},
            status=404,
        )

    user = request.user

    # User must already be registered (attendee created in step 2)
    try:
        attendee = Attendee.objects.get(event=event, user=user)
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_registered", "message": "You are not registered for this event."},
            status=400,
        )

    # Check if a completed payment already exists for this attendee
    if PaymentHistory.objects.filter(attendee=attendee, status='completed').exists():
        return api.create_response(
            request,
            {"code": "already_paid", "message": "Payment already completed."},
            status=400,
        )

    # Verify amount matches event registration fee
    expected_fee = attendee.registration_fee
    if data.amount != expected_fee:
        logger.warning(f"Amount mismatch: expected {expected_fee}, got {data.amount}")
        return api.create_response(
            request,
            {"code": "amount_mismatch", "message": "Payment amount does not match registration fee."},
            status=400,
        )

    # Call Toss Payments confirm API
    # Authorization: Basic base64(secretKey:)
    auth_string = base64.b64encode(f"{settings.TOSS_SECRET_KEY}:".encode()).decode()

    try:
        response = requests.post(
            f"{settings.TOSS_API_URL}/payments/confirm",
            headers={
                "Authorization": f"Basic {auth_string}",
                "Content-Type": "application/json",
            },
            json={
                "paymentKey": data.paymentKey,
                "orderId": data.orderId,
                "amount": data.amount,
            },
            timeout=30,
        )
    except requests.RequestException as e:
        logger.error(f"Toss API request failed: {e}")
        return api.create_response(
            request,
            {"code": "api_error", "message": "Failed to connect to payment service."},
            status=500,
        )

    if not response.ok:
        error_data = response.json()
        logger.error(f"Toss payment confirmation failed: {error_data}")
        return api.create_response(
            request,
            {
                "code": error_data.get("code", "payment_failed"),
                "message": error_data.get("message", "Payment confirmation failed."),
            },
            status=400,
        )

    # Parse successful response
    toss_payment = response.json()

    # Always create a new payment record (don't update cancelled ones)
    payment = PaymentHistory(
        attendee=attendee,
        event=event,
        amount=data.amount,
        status='completed',
        provider='toss',
        payment_type=toss_payment.get('method', 'card'),
        toss_order_id=data.orderId,
        toss_payment_key=data.paymentKey,
    )
    payment.copy_attendee_info(attendee)
    payment.copy_event_info(event)
    payment.save()

    logger.info(f"Payment confirmed: user={user.id}, event={event.id}, amount={data.amount}")

    return {
        "code": "success",
        "message": "Payment confirmed successfully.",
        "number": payment.toss_order_id or str(payment.id),
        "amount": payment.amount,
        "event_id": event.id,
        "event_name": event.name,
    }


@api.get("/payment/{order_id}/card-receipt")
def get_card_receipt(request, order_id: str):
    """
    Get Toss receipt URL for a card payment.
    Returns the URL to redirect to Toss's receipt page.
    """
    user = request.user

    # Find payment by order_id
    try:
        payment = PaymentHistory.objects.get(toss_order_id=order_id, attendee__user=user)
    except PaymentHistory.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_found", "message": "Payment not found."},
            status=404,
        )

    # Check if payment type is card
    if payment.payment_type != '카드':
        return api.create_response(
            request,
            {"code": "not_card", "message": "This payment is not a card payment."},
            status=400,
        )

    # The columns are named after Toss but hold NicePay's Moid/TID too, so the
    # provider - not the field names - decides whose API can answer for it.
    if payment.provider == 'nicepay' and payment.toss_payment_key:
        # NicePay serves the slip itself, keyed by TID; no API call needed.
        # The public lookup form (cs/transInfo/cardList.do) cannot be
        # prefilled - it takes no parameters and asks for a captcha.
        return {"code": "success",
                "receipt_url": nicepay.card_receipt_url(payment.toss_payment_key)}

    if payment.provider != 'toss':
        return api.create_response(
            request,
            {"code": "not_supported",
             "message": "A card slip is not available for this payment."},
            status=400,
        )

    # Validate secret key is configured
    if not settings.TOSS_SECRET_KEY:
        return api.create_response(
            request,
            {"code": "config_error", "message": "Payment service is not configured."},
            status=500,
        )

    # Call Toss Payments API to get payment details
    auth_string = base64.b64encode(f"{settings.TOSS_SECRET_KEY}:".encode()).decode()

    try:
        response = requests.get(
            f"{settings.TOSS_API_URL}/payments/orders/{order_id}",
            headers={
                "Authorization": f"Basic {auth_string}",
            },
            timeout=30,
        )
    except requests.RequestException as e:
        logger.error(f"Toss API request failed: {e}")
        return api.create_response(
            request,
            {"code": "api_error", "message": "Failed to connect to payment service."},
            status=500,
        )

    if not response.ok:
        error_data = response.json()
        logger.error(f"Toss API error: {error_data}")
        return api.create_response(
            request,
            {
                "code": error_data.get("code", "api_error"),
                "message": error_data.get("message", "Failed to get payment details."),
            },
            status=400,
        )

    toss_data = response.json()
    receipt_url = toss_data.get("receipt", {}).get("url", "")

    if not receipt_url:
        return api.create_response(
            request,
            {"code": "no_receipt", "message": "Receipt URL not available."},
            status=404,
        )

    return {"code": "success", "receipt_url": receipt_url}


def get_paypal_access_token():
    """Get PayPal OAuth2 access token."""
    auth = base64.b64encode(f"{settings.PAYPAL_CLIENT_ID}:{settings.PAYPAL_SECRET_KEY}".encode()).decode()
    response = requests.post(
        f"{settings.PAYPAL_API_URL}/v1/oauth2/token",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={"grant_type": "client_credentials"},
        timeout=30,
    )
    if response.ok:
        return response.json().get("access_token")
    logger.error(f"Failed to get PayPal access token: {response.text}")
    return None


# Not in a transaction: it writes nothing but the exchange-rate cache, and
# would otherwise hold that row locked across three calls to outside services.
@api.post("/payment/paypal/create-order", atomic=False)
def create_paypal_order(request, data: PayPalCreateOrderSchema):
    """
    Create a PayPal order for event registration payment.
    Returns the PayPal order ID for client-side approval.
    """
    logger.info(f"PayPal create order request: eventId={data.eventId}, amount={data.amount}, user={request.user}")

    # Check if user is authenticated
    if not request.user.is_authenticated:
        return api.create_response(
            request,
            {"code": "auth_required", "message": "Authentication required."},
            status=401,
        )

    disabled = ensure_provider_enabled(request, 'paypal')
    if disabled:
        return disabled

    # Validate PayPal is configured
    if not settings.PAYPAL_CLIENT_ID or not settings.PAYPAL_SECRET_KEY:
        logger.error("PayPal credentials are not configured")
        return api.create_response(
            request,
            {"code": "config_error", "message": "PayPal is not configured."},
            status=500,
        )

    # Get event by ID
    try:
        event = Event.objects.get(id=data.eventId)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "event_not_found", "message": "Event not found."},
            status=404,
        )

    user = request.user

    # User must already be registered
    try:
        attendee = Attendee.objects.get(event=event, user=user)
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_registered", "message": "You are not registered for this event."},
            status=400,
        )

    # Check if payment already completed
    if PaymentHistory.objects.filter(attendee=attendee, status='completed').exists():
        return api.create_response(
            request,
            {"code": "already_paid", "message": "Payment already completed."},
            status=400,
        )

    # Verify amount matches the fee for this attendee's tier
    if data.amount != attendee.registration_fee:
        return api.create_response(
            request,
            {"code": "amount_mismatch", "message": "Payment amount does not match registration fee."},
            status=400,
        )

    # Get PayPal access token
    access_token = get_paypal_access_token()
    if not access_token:
        return api.create_response(
            request,
            {"code": "auth_error", "message": "Failed to authenticate with PayPal."},
            status=500,
        )

    # Convert KRW to USD (PayPal doesn't support KRW)
    # Use cached exchange rate from DB (updated once per day)
    krw_to_usd_rate = None
    one_day_ago = timezone.now() - timedelta(days=1)

    # Check for cached rate
    try:
        cached_rate = ExchangeRate.objects.filter(
            currency_from='KRW',
            currency_to='USD',
            updated_at__gte=one_day_ago
        ).first()
        if cached_rate:
            krw_to_usd_rate = float(cached_rate.rate)
            logger.info(f"Using cached exchange rate: 1 KRW = {krw_to_usd_rate} USD (updated: {cached_rate.updated_at})")
    except Exception as e:
        logger.warning(f"Failed to read cached exchange rate: {e}")

    # Fetch fresh rate if no valid cache
    if krw_to_usd_rate is None:
        if not settings.OPENEXCHANGERATES_APP_ID:
            logger.error("OPENEXCHANGERATES_APP_ID is not configured")
            return api.create_response(
                request,
                {"code": "config_error", "message": "Exchange rate service is not configured."},
                status=500,
            )

        try:
            rate_response = requests.get(
                f"https://openexchangerates.org/api/latest.json?app_id={settings.OPENEXCHANGERATES_APP_ID}",
                timeout=10,
            )
            if not rate_response.ok:
                logger.error(f"Exchange rate API returned status {rate_response.status_code}")
                return api.create_response(
                    request,
                    {"code": "exchange_rate_error", "message": "Failed to fetch exchange rate."},
                    status=500,
                )
            rate_data = rate_response.json()
            krw_rate = rate_data.get("rates", {}).get("KRW")
            if not krw_rate:
                logger.error("KRW rate not found in exchange rate response")
                return api.create_response(
                    request,
                    {"code": "exchange_rate_error", "message": "KRW exchange rate not available."},
                    status=500,
                )
            krw_to_usd_rate = 1 / krw_rate
            logger.info(f"Fetched live exchange rate: 1 USD = {krw_rate} KRW")

            # Save to DB (delete existing first)
            ExchangeRate.objects.filter(currency_from='KRW', currency_to='USD').delete()
            ExchangeRate.objects.create(
                currency_from='KRW',
                currency_to='USD',
                rate=krw_to_usd_rate
            )
        except Exception as e:
            logger.error(f"Failed to fetch exchange rate: {e}")
            return api.create_response(
                request,
                {"code": "exchange_rate_error", "message": "Failed to fetch exchange rate."},
                status=500,
            )

    amount_usd = round(data.amount * krw_to_usd_rate, 2)
    amount_str = f"{amount_usd:.2f}"

    logger.info(f"Converting {data.amount} KRW to {amount_str} USD (rate: {krw_to_usd_rate})")

    # Create PayPal order
    try:
        response = requests.post(
            f"{settings.PAYPAL_API_URL}/v2/checkout/orders",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={
                "intent": "CAPTURE",
                "purchase_units": [{
                    "amount": {
                        "currency_code": "USD",
                        "value": amount_str,
                    },
                    "description": f"Registration for {event.name}",
                    # Binds the order to this event and payer. Capture refuses
                    # anything else, so an order created for a cheap event
                    # cannot be captured against an expensive one.
                    "custom_id": f"{event.id}:{user.id}",
                }],
            },
            timeout=30,
        )
    except requests.RequestException as e:
        logger.error(f"PayPal API request failed: {e}")
        return api.create_response(
            request,
            {"code": "api_error", "message": "Failed to connect to PayPal."},
            status=500,
        )

    if not response.ok:
        error_data = response.json()
        logger.error(f"PayPal order creation failed: {error_data}")
        return api.create_response(
            request,
            {"code": "paypal_error", "message": "Failed to create PayPal order."},
            status=400,
        )

    paypal_order = response.json()
    order_id = paypal_order.get("id")

    logger.info(f"PayPal order created: {order_id} for user={user.id}, event={event.id}")

    return {
        "code": "success",
        "orderId": order_id,
    }


@api.post("/payment/paypal/capture-order")
def capture_paypal_order(request, data: PayPalCaptureOrderSchema):
    """
    Capture a PayPal order after user approval.
    Creates a PaymentHistory record on success.
    """
    logger.info(f"PayPal capture order request: orderId={data.orderId}, eventId={data.eventId}, user={request.user}")

    # Check if user is authenticated
    if not request.user.is_authenticated:
        return api.create_response(
            request,
            {"code": "auth_required", "message": "Authentication required."},
            status=401,
        )

    disabled = ensure_provider_enabled(request, 'paypal')
    if disabled:
        return disabled

    # Validate PayPal is configured
    if not settings.PAYPAL_CLIENT_ID or not settings.PAYPAL_SECRET_KEY:
        return api.create_response(
            request,
            {"code": "config_error", "message": "PayPal is not configured."},
            status=500,
        )

    # Get event by ID
    try:
        event = Event.objects.get(id=data.eventId)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "event_not_found", "message": "Event not found."},
            status=404,
        )

    user = request.user

    # User must already be registered
    try:
        attendee = Attendee.objects.get(event=event, user=user)
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_registered", "message": "You are not registered for this event."},
            status=400,
        )

    # Check if payment already completed
    if PaymentHistory.objects.filter(attendee=attendee, status='completed').exists():
        return api.create_response(
            request,
            {"code": "already_paid", "message": "Payment already completed."},
            status=400,
        )

    # Get PayPal access token
    access_token = get_paypal_access_token()
    if not access_token:
        return api.create_response(
            request,
            {"code": "auth_error", "message": "Failed to authenticate with PayPal."},
            status=500,
        )

    # Capture PayPal order
    try:
        response = requests.post(
            f"{settings.PAYPAL_API_URL}/v2/checkout/orders/{data.orderId}/capture",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            timeout=30,
        )
    except requests.RequestException as e:
        logger.error(f"PayPal capture request failed: {e}")
        return api.create_response(
            request,
            {"code": "api_error", "message": "Failed to connect to PayPal."},
            status=500,
        )

    if not response.ok:
        error_data = response.json()
        logger.error(f"PayPal capture failed: {error_data}")
        return api.create_response(
            request,
            {"code": "paypal_error", "message": "Failed to capture PayPal payment."},
            status=400,
        )

    paypal_capture = response.json()

    # Verify capture was successful
    if paypal_capture.get("status") != "COMPLETED":
        return api.create_response(
            request,
            {"code": "capture_incomplete", "message": "Payment was not completed."},
            status=400,
        )

    unit = paypal_capture.get("purchase_units", [{}])[0]
    capture_data = unit.get("payments", {}).get("captures", [{}])[0]

    # The order must be the one we created for this event and this payer.
    # Without this, a client could approve an order for a cheap event and then
    # capture it against an expensive one, since both orderId and eventId are
    # client-supplied and PayPal will happily capture a valid unpaid order.
    custom_id = capture_data.get("custom_id") or unit.get("custom_id") or ""
    expected_custom_id = f"{event.id}:{user.id}"
    if custom_id != expected_custom_id:
        logger.error(
            f"PayPal order/event mismatch: order={data.orderId} "
            f"custom_id={custom_id!r} expected={expected_custom_id!r}"
        )
        return api.create_response(
            request,
            {"code": "order_mismatch", "message": "This payment does not belong to this registration."},
            status=400,
        )

    # PaymentHistory.amount is KRW everywhere else (Toss, NicePay); the PayPal
    # charge is the USD conversion of exactly this fee, so store the fee rather
    # than a USD figure truncated to whole dollars.
    amount = attendee.registration_fee
    paid_usd = capture_data.get("amount", {}).get("value")

    # Create PaymentHistory record
    payment = PaymentHistory(
        attendee=attendee,
        event=event,
        amount=amount,
        status='completed',
        provider='paypal',
        payment_type='PayPal',
        toss_order_id=data.orderId,  # Store PayPal order ID in toss_order_id field
        toss_payment_key=capture_data.get("id", ""),  # Store PayPal capture ID
    )
    payment.copy_attendee_info(attendee)
    payment.copy_event_info(event)
    payment.save()

    logger.info(f"PayPal payment captured: user={user.id}, event={event.id}, amount={amount} KRW (charged {paid_usd} USD)")

    return {
        "code": "success",
        "message": "Payment confirmed successfully.",
        "number": payment.toss_order_id or str(payment.id),
        "amount": payment.amount,
        "event_id": event.id,
        "event_name": event.name,
    }


# ===== NicePay =====

@api.post("/payment/nicepay/prepare", response=NicePayPrepareResponseSchema)
def prepare_nicepay_payment(request, data: NicePayPrepareSchema):
    """
    Prepare a NicePay authenticated payment (인증결제).

    Records the pending transaction server-side and returns the signed payment
    window parameters for goPay(). The amount and the paying attendee are fixed
    here so the callback - which arrives without our session cookie - can
    validate the result against a trusted record instead of the POST body.
    """
    disabled = ensure_provider_enabled(request, 'nicepay')
    if disabled:
        return disabled

    if not nicepay.is_configured():
        logger.error("NicePay is not configured (NICEPAY_MID / NICEPAY_MERCHANT_KEY)")
        return api.create_response(
            request,
            {"code": "config_error", "message": "Payment service is not configured."},
            status=500,
        )

    if not settings.NICEPAY_RETURN_URL:
        logger.error("NICEPAY_RETURN_URL is not configured")
        return api.create_response(
            request,
            {"code": "config_error", "message": "Payment service is not configured."},
            status=500,
        )

    if data.payMethod not in nicepay.PAY_METHODS:
        return api.create_response(
            request,
            {"code": "invalid_pay_method", "message": "Unsupported payment method."},
            status=400,
        )

    try:
        event = Event.objects.get(id=data.eventId)
    except Event.DoesNotExist:
        return api.create_response(
            request,
            {"code": "event_not_found", "message": "Event not found."},
            status=404,
        )

    user = request.user

    try:
        attendee = Attendee.objects.get(event=event, user=user)
    except Attendee.DoesNotExist:
        return api.create_response(
            request,
            {"code": "not_registered", "message": "You are not registered for this event."},
            status=400,
        )

    if PaymentHistory.objects.filter(attendee=attendee, status='completed').exists():
        return api.create_response(
            request,
            {"code": "already_paid", "message": "Payment already completed."},
            status=400,
        )

    amount = attendee.registration_fee
    if amount <= 0:
        return api.create_response(
            request,
            {"code": "no_fee", "message": "This event has no registration fee."},
            status=400,
        )

    # Moid must be unique; retry on the (unlikely) collision.
    order_id = generate_order_id()
    for _ in range(5):
        if not NicePayTransaction.objects.filter(order_id=order_id).exists():
            break
        order_id = generate_order_id()
    else:
        logger.error("Could not allocate a unique NicePay order id")
        return api.create_response(
            request,
            {"code": "order_id_error", "message": "Could not start the payment. Please try again."},
            status=500,
        )

    transaction = NicePayTransaction.objects.create(
        order_id=order_id,
        attendee=attendee,
        event=event,
        amount=amount,
        pay_method=data.payMethod,
        status='pending',
    )

    buyer_name = attendee.korean_name or f"{attendee.first_name} {attendee.last_name}".strip()

    try:
        params = nicepay.build_payment_window_params(
            order_id=transaction.order_id,
            amount=amount,
            goods_name=event.name,
            return_url=settings.NICEPAY_RETURN_URL,
            pay_method=data.payMethod,
            buyer_name=buyer_name,
            buyer_email=user.email or '',
        )
    except nicepay.NicePayError as e:
        transaction.status = 'failed'
        transaction.result_message = e.message
        transaction.save()
        return api.create_response(
            request,
            {"code": e.code, "message": e.message},
            status=500,
        )

    logger.info(
        f"NicePay payment prepared: user={user.id}, event={event.id}, "
        f"order_id={transaction.order_id}, amount={amount}"
    )

    return {
        "code": "success",
        "jsSdkUrl": nicepay.JS_SDK_URL,
        "returnUrl": settings.NICEPAY_RETURN_URL,
        "params": params,
    }


# ===== Privacy Policy =====

@api.get("/privacy-policy", response=PrivacyPolicySchema, auth=None)
def get_privacy_policy(request):
    """Get rendered privacy policy content (public endpoint)."""
    policy = PrivacyPolicy.get_instance()
    return {
        'content_en': policy.render_content('en'),
        'content_ko': policy.render_content('ko'),
        'updated_at': policy.updated_at.isoformat() if policy.updated_at else '',
    }


@api.get("/admin/privacy-policy", response=PrivacyPolicyAdminSchema)
@ensure_staff
def get_privacy_policy_admin(request):
    """Get raw privacy policy content for editing (admin only)."""
    policy = PrivacyPolicy.get_instance()
    return {
        'content_en': policy.content_en,
        'content_ko': policy.content_ko,
        'updated_at': policy.updated_at.isoformat() if policy.updated_at else '',
    }


@api.post("/admin/privacy-policy", response=PrivacyPolicyAdminSchema)
@ensure_staff
def update_privacy_policy(request, data: PrivacyPolicyUpdateSchema):
    """Update privacy policy content (admin only)."""
    policy = PrivacyPolicy.get_instance()
    policy.content_en = data.content_en
    policy.content_ko = data.content_ko
    policy.save()
    return {
        'content_en': policy.content_en,
        'content_ko': policy.content_ko,
        'updated_at': policy.updated_at.isoformat() if policy.updated_at else '',
    }


# ===== Terms of Service =====

@api.get("/terms-of-service", response=TermsOfServiceSchema, auth=None)
def get_terms_of_service(request):
    """Get rendered terms of service content (public endpoint)."""
    terms = TermsOfService.get_instance()
    return {
        'content_en': terms.render_content('en'),
        'content_ko': terms.render_content('ko'),
        'updated_at': terms.updated_at.isoformat() if terms.updated_at else '',
    }


@api.get("/admin/terms-of-service", response=TermsOfServiceAdminSchema)
@ensure_staff
def get_terms_of_service_admin(request):
    """Get raw terms of service content for editing (admin only)."""
    terms = TermsOfService.get_instance()
    return {
        'content_en': terms.content_en,
        'content_ko': terms.content_ko,
        'updated_at': terms.updated_at.isoformat() if terms.updated_at else '',
    }


@api.post("/admin/terms-of-service", response=TermsOfServiceAdminSchema)
@ensure_staff
def update_terms_of_service(request, data: TermsOfServiceUpdateSchema):
    """Update terms of service content (admin only)."""
    terms = TermsOfService.get_instance()
    terms.content_en = data.content_en
    terms.content_ko = data.content_ko
    terms.save()
    return {
        'content_en': terms.content_en,
        'content_ko': terms.content_ko,
        'updated_at': terms.updated_at.isoformat() if terms.updated_at else '',
    }


# ===== Editor File Upload =====

@api.post("/upload/editor-file")
@ensure_staff
def upload_editor_file(request):
    """
    Upload a file for the rich text editor (staff only).
    Accepts images and attachments via base64 encoding.
    Returns the URL of the uploaded file.
    """
    data = read_body(request)
    file_name = data.get("file_name", "")
    file_content_b64 = data.get("file_content", "")
    file_type = data.get("file_type", "image")  # 'image' or 'attachment'

    if not file_name or not file_content_b64:
        return api.create_response(
            request,
            {"code": "missing_fields", "message": "File name and content are required."},
            status=400,
        )

    # Decode base64 content
    try:
        # Handle data URL format (e.g., "data:image/png;base64,...")
        if "," in file_content_b64:
            file_content = base64.b64decode(file_content_b64.split(",")[1])
        else:
            file_content = base64.b64decode(file_content_b64)
    except (ValueError, IndexError):
        return api.create_response(
            request,
            {"code": "invalid_file", "message": "Invalid file content encoding."},
            status=400,
        )

    # Validate file
    is_valid, error_message = validate_editor_file(file_name, file_content, file_type)
    if not is_valid:
        return api.create_response(
            request,
            {"code": "invalid_file", "message": error_message},
            status=400,
        )

    # Sanitize filename and create unique path
    safe_filename = sanitize_filename(file_name)
    folder = "editor/images" if file_type == "image" else "editor/attachments"
    file_path = f"{folder}/{uuid.uuid4()}/{safe_filename}"

    # Save file
    file = ContentFile(file_content)
    saved_path = default_storage.save(file_path, file)

    # Return the URL
    file_url = f"/media/{saved_path}"

    return {
        "code": "success",
        "url": file_url,
        "filename": safe_filename,
    }

# ── API keys ────────────────────────────────────────────────────────────────
# Superuser-only: a key acts as the user it is bound to. The secret is returned
# exactly once, by add/rotate; only its hash is stored.

@api.get("/admin/apikeys", response=List[ApiKeySchema])
@ensure_superuser
def list_api_keys(request):
    return ApiKey.objects.select_related("user").all()


@api.post("/admin/apikey/add", response=MessageSchema)
@ensure_superuser
def add_api_key(request):
    data = read_body(request)
    name = (data.get("name") or "").strip()
    user_id = data.get("user_id")
    if not name or not user_id:
        return api.create_response(
            request, {"code": "missing_fields", "message": "name and user_id are required."},
            status=400)
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return api.create_response(
            request, {"code": "not_found", "message": "User not found."}, status=404)
    _, raw = ApiKey.generate(name=name, user=user)
    # The only time the plaintext exists outside the caller's hands.
    return {"code": "success", "message": raw}


@api.post("/admin/apikey/{key_id}/rotate", response=MessageSchema)
@ensure_superuser
def rotate_api_key(request, key_id: int):
    try:
        key = ApiKey.objects.get(id=key_id)
    except ApiKey.DoesNotExist:
        return api.create_response(
            request, {"code": "not_found", "message": "Key not found."}, status=404)
    return {"code": "success", "message": key.rotate()}


@api.post("/admin/apikey/{key_id}/revoke", response=MessageSchema)
@ensure_superuser
def revoke_api_key(request, key_id: int):
    data = read_body(request) if request.body else {}
    revoked = data.get("revoked", True)
    try:
        key = ApiKey.objects.get(id=key_id)
    except ApiKey.DoesNotExist:
        return api.create_response(
            request, {"code": "not_found", "message": "Key not found."}, status=404)
    key.revoked_at = timezone.now() if revoked else None
    key.save(update_fields=["revoked_at"])
    return {"code": "success", "message": "Key revoked." if revoked else "Key re-enabled."}


@api.get("/admin/backup")
@ensure_superuser
def download_backup(request):
    """Stream a .tar.gz of the whole database and media (superuser only)."""
    if not db_backup.is_supported():
        return api.create_response(
            request,
            {"code": "unsupported", "message": "Backups require a PostgreSQL database."},
            status=400,
        )
    try:
        fd, path = tempfile.mkstemp(suffix=".tar.gz")
        os.close(fd)
        db_backup.create_backup(path)
    except db_backup.BackupError as exc:
        return api.create_response(
            request, {"code": "backup_failed", "message": str(exc)}, status=500)

    # Unlink now: the open handle keeps the bytes readable until FileResponse
    # finishes streaming and closes it, so nothing is left in /tmp afterwards.
    handle = open(path, "rb")
    os.unlink(path)
    filename = f"ieum-backup-{_dt.now().strftime('%Y%m%d-%H%M%S')}.tar.gz"
    return FileResponse(handle, as_attachment=True, filename=filename,
                        content_type="application/gzip")


# Not in a transaction: the restore replaces the whole database from a psql
# session that terminates every other connection, ours included.
@api.post("/admin/restore", response=MessageSchema, atomic=False)
@ensure_superuser
def restore_backup(request, file: UploadedFile = File(...)):
    """Replace the whole database and media from an uploaded backup (superuser)."""
    if not db_backup.is_supported():
        return api.create_response(
            request,
            {"code": "unsupported", "message": "Restore requires a PostgreSQL database."},
            status=400,
        )
    try:
        db_backup.restore_backup(file)
    except db_backup.BackupError as exc:
        return api.create_response(
            request, {"code": "restore_failed", "message": str(exc)}, status=400)
    logger.warning("Database restored from an uploaded backup by user=%s",
                   getattr(request.user, "username", None))
    return {"code": "success",
            "message": "Database restored. You may need to sign in again."}


@api.post("/admin/apikey/{key_id}/delete", response=MessageSchema)
@ensure_superuser
def delete_api_key(request, key_id: int):
    ApiKey.objects.filter(id=key_id).delete()
    return {"code": "success", "message": "Key deleted."}
