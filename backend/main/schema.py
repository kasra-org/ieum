
from ninja import Schema

from typing import Dict, List, Union, Optional
from datetime import date, datetime

from main.models import User, Attendee, Abstract, OnSiteAttendee, Institution
from main.utils import docx_to_html, odt_to_html

class LoginSchema(Schema):
    email: str
    password: str

class ResendVerificationSchema(Schema):
    email: str
    verification_key: str

class GenerateVerificationKeySchema(Schema):
    email: str

class VerificationKeyResponseSchema(Schema):
    key: str

class MessageSchema(Schema):
    code: str
    message: str = ""

class InstitutionSchema(Schema):
    id: int
    name_en: str
    name_ko: str

class GuestUserCreateSchema(Schema):
    """Admin-created test account"""
    email: str
    password: str
    first_name: str
    last_name: str
    korean_name: str = ""
    nationality: int = 1
    job_title: str = "Guest"
    department: str = ""
    institute: Optional[int] = None


class GuestPasswordSchema(Schema):
    """Direct password set for an admin-created guest account"""
    password: str


class InstitutionCreateSchema(Schema):
    name_en: str
    name_ko: str = ""

def prefetched(obj, attr, manager):
    """The list a list endpoint attached as `attr` (Prefetch to_attr), else
    the related manager's rows - so one schema serves lists and single rows."""
    rows = getattr(obj, attr, None)
    return rows if rows is not None else getattr(obj, manager).all()


def linked_account(user, provider):
    """The user's linked social account for `provider`, or None.

    Picked from the accounts rather than filtered for, so a list endpoint that
    prefetched them pays nothing per user. Filtering bypassed the prefetch and
    cost a count and a fetch per provider - four queries a user.
    """
    accounts = prefetched(user, 'social_accounts', 'socialaccount_set')
    return next((a for a in accounts if a.provider == provider), None)


class UserSchema(Schema):
    id: int
    username: str
    email: str
    first_name: str
    middle_initial: str
    korean_name: str
    last_name: str
    name: str
    orcid: str
    google: str
    nationality: int
    job_title: str
    department: str
    institute: Optional[int]
    institute_en: str
    institute_ko: str
    disability: str
    dietary: str
    is_staff: bool
    is_active: bool
    is_guest: bool
    date_joined: str
    email_verified: bool

    @staticmethod
    def resolve_institute(user: User) -> Optional[int]:
        if user.institute:
            return user.institute.id
        return None

    @staticmethod
    def resolve_institute_en(user: User) -> str:
        if user.institute:
            return user.institute.name_en
        return ""

    @staticmethod
    def resolve_institute_ko(user: User) -> str:
        if user.institute:
            return user.institute.name_ko
        return ""

    @staticmethod
    def resolve_orcid(user: User) -> str:
        account = linked_account(user, 'orcid')
        return account.uid if account else ""

    @staticmethod
    def resolve_google(user: User) -> str:
        account = linked_account(user, 'google')
        if account is None:
            return ""
        # Return the Gmail address from extra_data if available
        extra_data = account.extra_data
        if extra_data and 'email' in extra_data:
            return extra_data['email']
        return account.uid

    @staticmethod
    def resolve_name(user: User) -> str:
        name = user.first_name
        if user.middle_initial:
            name += " " + user.middle_initial
        name += " " + user.last_name
        return name

    @staticmethod
    def resolve_date_joined(user: User) -> str:
        return user.date_joined.isoformat()

    @staticmethod
    def resolve_email_verified(user: User) -> bool:
        # Picked from the addresses so a prefetching list pays nothing per
        # user; a filtered query here was one more query for every row.
        addresses = prefetched(user, 'email_addresses', 'emailaddress_set')
        primary = next((e for e in addresses if e.primary), None)
        return primary.verified if primary else False


class UserPageSchema(Schema):
    items: List[UserSchema]
    total: int
    offset: int
    limit: int


class PublicUserSchema(Schema):
    """
    A restricted user schema for public-facing endpoints.
    Excludes sensitive fields like is_staff, disability, dietary, etc.
    """
    id: int
    first_name: str
    middle_initial: str
    korean_name: str
    last_name: str
    name: str
    job_title: str
    institute_en: str
    institute_ko: str

    @staticmethod
    def resolve_institute_en(user: User) -> str:
        if user.institute:
            return user.institute.name_en
        return ""

    @staticmethod
    def resolve_institute_ko(user: User) -> str:
        if user.institute:
            return user.institute.name_ko
        return ""

    @staticmethod
    def resolve_name(user: User) -> str:
        name = user.first_name
        if user.middle_initial:
            name += " " + user.middle_initial
        name += " " + user.last_name
        return name


class PublicOrganizerSchema(Schema):
    """An organizer on the public event page: no contact address."""
    id: int
    organizer_type: str
    name: str
    korean_name: str
    affiliation: str
    affiliation_ko: str
    order: int

class OrganizerSchema(Schema):
    id: int
    organizer_type: str
    name: str
    korean_name: str
    email: str
    affiliation: str
    affiliation_ko: str
    order: int


class RegistrationCategorySchema(Schema):
    id: int
    name: str
    name_ko: str
    fee: int
    onsite_fee: Union[int, None]
    order: int
    is_active: bool


class EventSchema(Schema):
    id: int
    name: str
    description: str
    category: str
    link_info: str
    start_date: date
    end_date: date
    venue: str
    venue_ko: str
    venue_address: str
    venue_address_ko: str
    venue_latitude: Union[float, None]
    venue_longitude: Union[float, None]
    organizers: List[PublicOrganizerSchema]
    organizers_en: str
    organizers_ko: str
    main_languages: List[str]
    registration_deadline: Union[date, None]
    has_onsite_fee: bool
    has_tiered_fees: bool
    registration_categories: List[RegistrationCategorySchema]
    accepts_abstract: bool
    abstract_submission_type: str
    external_abstract_url: str
    abstract_deadline: Union[date, None]
    published: bool
    is_invitation_only: bool

    @staticmethod
    def resolve_is_invitation_only(obj):
        return bool(obj.invitation_code)

    @staticmethod
    def resolve_organizers(obj):
        return obj.organizers

    @staticmethod
    def resolve_registration_categories(event) -> list:
        # Only what is on offer; retired categories stay on their attendees.
        return event.active_categories

class PaginatedEventsSchema(Schema):
    events: List[EventSchema]
    total: int
    offset: int
    limit: int
    # First page only - see get_events.
    featured: Union[List[EventSchema], None] = None
    years: Union[List[int], None] = None
    counts: Union[Dict[str, int], None] = None
    
class VenueSchema(Schema):
    short_name: str
    long_name: str

class EmailAttachmentSchema(Schema):
    id: int
    file_path: str
    filename: str
    size: int
    url: str


class EmailTemplateSchema(Schema):
    subject: str
    body: str
    attachments: List[EmailAttachmentSchema] = []

class InvitationSchema(Schema):
    """Enough for the invite page to say what is on offer, and to whom."""
    email: str
    fee_waived: bool
    is_accepted: bool
    event_id: int
    event_name: str
    event_start_date: date
    event_end_date: date
    event_venue: str

    @staticmethod
    def resolve_event_id(inv) -> int:
        return inv.event_id

    @staticmethod
    def resolve_event_name(inv) -> str:
        return inv.event.name

    @staticmethod
    def resolve_event_start_date(inv) -> date:
        return inv.event.start_date

    @staticmethod
    def resolve_event_end_date(inv) -> date:
        return inv.event.end_date

    @staticmethod
    def resolve_event_venue(inv) -> str:
        return inv.event.venue


class EventAdminSchema(Schema):
    id: int
    name: str
    description: str
    category: str
    link_info: str
    start_date: date
    end_date: date
    venue: str
    venue_ko: str
    venue_address: str
    venue_address_ko: str
    venue_latitude: Union[float, None]
    venue_longitude: Union[float, None]
    organizers: List[OrganizerSchema]
    organizers_en: str
    organizers_ko: str
    main_languages: List[str]
    registration_deadline: Union[date, None]
    capacity: int
    has_onsite_fee: bool
    has_tiered_fees: bool
    registration_categories: List[RegistrationCategorySchema]
    accepts_abstract: bool
    abstract_submission_type: str
    external_abstract_url: str
    abstract_deadline: Union[date, None]
    capacity_abstract: Union[int, None]
    max_votes: Union[int, None]
    email_template_registration: Union[EmailTemplateSchema, None]
    email_template_abstract_submission: Union[EmailTemplateSchema, None]
    email_template_certificate: Union[EmailTemplateSchema, None]
    email_template_invitation: Union[EmailTemplateSchema, None]
    email_template_receipt: Union[EmailTemplateSchema, None] = None
    invitation_code: str
    onsite_code: str
    published: bool
    is_archived: bool
    main_admin_id: Union[int, None]
    created_by_id: Union[int, None]
    nametag_paper_width: float
    nametag_paper_height: float
    nametag_orientation: str

    @staticmethod
    def resolve_organizers(obj):
        return obj.organizers

    @staticmethod
    def resolve_registration_categories(event) -> list:
        # Only what is on offer; retired categories stay on their attendees.
        return event.active_categories

class RegistrationStatusSchema(Schema):
    registered: bool
    payment_status: Union[str, None] = None  # 'pending', 'completed', or None (free event/not registered)
    # Every event page asks this to label its abstract button, so it is
    # answered here rather than by fetching the abstract itself.
    abstract_submitted: bool = False

class QuestionSchema(Schema):
    id: int
    question: dict

class AnswerSchema(Schema):
    id: int
    reference: Optional[QuestionSchema] = None
    question: str
    answer: Union[str, int]

class StatsSchema(Schema):
    registered: int
    abstracts: int

class AttendeeSchema(Schema):
    id: int
    attendee_nametag_id: int
    user: Optional[UserSchema] = None
    first_name: str
    middle_initial: str
    last_name: str
    korean_name: str
    name: str
    nationality: int
    institute: str
    institute_ko: str
    department: str
    job_title: str
    disability: str
    dietary: str
    user_email: str
    is_attended: bool
    category: Union[int, None] = None
    category_name: str
    category_name_ko: str
    registration_fee: int
    payment_status: str
    # Whether an admin waived this registration's fee, and whether it ends up
    # free either way - a speaker is exempt without the waiver being set.
    fee_waived: bool
    is_fee_exempt: bool
    # The admin table's "type" column: the roles an admin gave (`roles`),
    # plus speaker and/or chair from the speaker list - none of them all
    # being a general participant.
    roles: List[str]
    is_speaker: bool
    is_chair: bool
    # Whether they submitted an abstract to this event. Only the admin lists
    # read it (see admin_attendee_rows); elsewhere it is left out as None.
    has_abstract: Optional[bool] = None
    registered_at: str
    custom_answers: List[AnswerSchema]

    @staticmethod
    def resolve_category(da: Attendee):
        return da.category_id

    @staticmethod
    def resolve_custom_answers(da: Attendee) -> list:
        return prefetched(da, 'answer_list', 'custom_answers')

    @staticmethod
    def resolve_registration_fee(da: Attendee) -> int:
        return da.registration_fee

    @staticmethod
    def resolve_is_speaker(da: Attendee) -> bool:
        return 'speaker' in da.speaker_roles

    @staticmethod
    def resolve_is_chair(da: Attendee) -> bool:
        return 'chair' in da.speaker_roles

    @staticmethod
    def resolve_has_abstract(da: Attendee):
        return getattr(da, 'has_abstract', None)

    @staticmethod
    def resolve_payment_status(da: Attendee) -> str:
        return da.payment_status

    @staticmethod
    def resolve_is_fee_exempt(da: Attendee) -> bool:
        return da.is_fee_exempt

    @staticmethod
    def resolve_registered_at(da: Attendee) -> str:
        # Shown on the unpaid list so organisers can see how long a registration
        # has been waiting to be paid.
        return da.created_at.isoformat() if da.created_at else ''

    @staticmethod
    def resolve_name(da: Attendee) -> str:
        name = da.first_name
        if da.middle_initial:
            name += " " + da.middle_initial
        name += " " + da.last_name
        return name

class PublicSpeakerSchema(Schema):
    """What anyone may see of a speaker: no address, nothing about payment."""
    id: int
    name: str
    korean_name: str
    affiliation: str
    affiliation_ko: str
    is_domestic: bool
    is_speaker: bool
    is_chair: bool
    type: str

class SpeakerSchema(Schema):
    id: int
    name: str
    korean_name: str
    email: str
    affiliation: str
    affiliation_ko: str
    is_domestic: bool
    is_payment_exempt: bool
    is_speaker: bool
    is_chair: bool
    type: str
    # The three below are matched to the speaker's registration by address, as
    # the fee exemption is, and set on each row by get_speakers_for_admin from
    # one lookup for the whole event rather than queried per speaker.

    # Whether this speaker has registered yet, so the admin table can say so
    # next to the exemption tick.
    is_registered: bool = False

    # Whether they have already paid: the exemption tick is then locked off,
    # since waiving a settled fee would report the registration as free.
    has_paid: bool = False

    # The abstract they submitted for this event, if any. Admin-only: the
    # public speaker list carries none of this.
    abstract_title: str = ''

class AttendeeUpdateSchema(Schema):
    """An attendee update's answer: the saved row comes back with it, so the
    admin page can show the change at once instead of reloading every list."""
    code: str
    message: str
    attendee: Optional[AttendeeSchema] = None


class AbstractShortSchema(Schema):
    id: int
    attendee: AttendeeSchema
    title: str
    type: str
    wants_short_talk: bool
    presentation_type: str
    is_reviewable: bool
    votes: int
    link: str
    @staticmethod
    def resolve_votes(abstract: Abstract) -> int:
        # The admin list annotates the count; a single abstract still counts.
        annotated = getattr(abstract, 'vote_count', None)
        return annotated if annotated is not None else abstract.votes.count()
    @staticmethod
    def resolve_link(abstract: Abstract) -> str:
        from django.conf import settings
        import os
        full_path = os.path.join(settings.HEADLESS_URL_ROOT, settings.MEDIA_URL, abstract.file_path)
        return full_path
    
class AbstractSchema(Schema):
    id: int
    attendee: AttendeeSchema
    title: str
    body: str
    type: str
    wants_short_talk: bool
    presentation_type: str
    is_reviewable: bool
    votes: int
    link: str
    @staticmethod
    def resolve_votes(abstract: Abstract) -> int:
        return abstract.votes.count()
    @staticmethod
    def resolve_body(abstract: Abstract) -> str:
        from django.conf import settings
        import os
        full_path = os.path.join(settings.MEDIA_ROOT, abstract.file_path)
        try:
            if full_path.endswith(".docx"):
                return docx_to_html(full_path)
            elif full_path.endswith(".odt"):
                return odt_to_html(full_path)
        except:
            return "An error occured while trying to convert the file to HTML. Please contact the administrator."
    @staticmethod
    def resolve_link(abstract: Abstract) -> str:
        from django.conf import settings
        import os
        full_path = os.path.join(settings.HEADLESS_URL_ROOT, settings.MEDIA_URL, abstract.file_path)
        return full_path
    
class AbstractUserSchema(Schema):
    """Schema for user's own abstract - excludes votes.

    `body` is the file converted to HTML, and is only filled in when the
    caller asks for it (get_user_abstract's include_body) - converting is the
    expensive part, and only the author's preview shows it.
    """
    id: int
    attendee: AttendeeSchema
    title: str
    body: Optional[str] = None
    type: str
    wants_short_talk: bool
    presentation_type: str
    is_reviewable: bool
    link: str
    @staticmethod
    def resolve_link(abstract: Abstract) -> str:
        from django.conf import settings
        import os
        full_path = os.path.join(settings.HEADLESS_URL_ROOT, settings.MEDIA_URL, abstract.file_path)
        return full_path

class ReviewAuthorSchema(Schema):
    """An abstract's author as a reviewer sees them: who, and from where.

    Reviewers are ordinary attendees, so nothing else of the registration -
    contact details, dietary or disability notes, payment - reaches them.
    """
    name: str
    first_name: str
    middle_initial: str
    last_name: str
    korean_name: str
    institute: str
    institute_ko: str
    department: str

class ReviewAbstractShortSchema(Schema):
    id: int
    attendee: Optional[ReviewAuthorSchema] = None
    title: str
    presentation_type: str
    is_reviewable: bool
    # No file link: reviewers read the converted body, and the file itself is
    # served only to its author and the event's admins.

class ReviewAbstractSchema(ReviewAbstractShortSchema):
    body: str
    resolve_body = staticmethod(AbstractSchema.resolve_body)

class ReviewerVoteSchema(Schema):
    id: int
    voted_abstracts: List[ReviewAbstractShortSchema]

class AbstractVoteSchema(Schema):
    id: int
    reviewer: AttendeeSchema
    voted_abstracts: List[AbstractShortSchema]

class OnSiteAttendeeSchema(Schema):
    id: int
    onsiteattendee_nametag_id: int
    name: str
    email: str
    institute: str
    job_title: str
    is_confirmed: bool
    category: Union[int, None] = None
    category_name: str
    category_name_ko: str
    registration_fee: int
    is_registration_complete: bool
    # Their completed desk payment, if any - the row's receipt icons open
    # /receipt/t/<receipt_token> and send it by the payment's id. Only the
    # admin lists load them (filtered_onsite); elsewhere they are None.
    receipt_payment_id: Optional[int] = None
    receipt_token: Optional[str] = None

    @staticmethod
    def resolve_category(oa: OnSiteAttendee):
        return oa.category_id

    @staticmethod
    def resolve_receipt_payment_id(oa: OnSiteAttendee):
        return getattr(oa, 'receipt_payment_id', None)

    @staticmethod
    def resolve_receipt_token(oa: OnSiteAttendee):
        return getattr(oa, 'receipt_token', None)

class PaymentHistorySchema(Schema):
    number: str
    checkout_date: str
    amount: int
    # None once the event itself is deleted; the copies below remain.
    event_id: Optional[int] = None
    # Only for an admin of the event viewing a walk-in's receipt by its link:
    # what the receipt page needs to offer sending it.
    payment_id: Optional[int] = None
    send_to: Optional[str] = None
    event_name: str
    start_date: str
    end_date: str
    venue: str
    venue_ko: str
    organizers_en: str
    organizers_ko: str
    status: str
    payment_type: str
    # Toss and NicePay both label a card payment '카드', so the slip button
    # needs the provider to know whose receipt service to ask.
    provider: str = "toss"
    attendee_name: str
    attendee_name_ko: str
    attendee_institute: str
    attendee_institute_ko: str


class BusinessSettingsSchema(Schema):
    business_name: str
    business_registration_number: str
    address: str
    representative: str
    phone: str
    email: str
    timezone: str
    business_name_en: str = ""
    address_en: str = ""
    representative_en: str = ""


class BusinessSettingsUpdateSchema(Schema):
    business_name: str = ""
    business_registration_number: str = ""
    address: str = ""
    representative: str = ""
    phone: str = ""
    email: str = ""
    timezone: str = "Asia/Seoul"
    business_name_en: str = ""
    address_en: str = ""
    representative_en: str = ""


class AccountSettingsSchema(Schema):
    account_deletion_period: int
    account_warning_period: int
    attendee_retention_years: int
    payment_retention_years: int
    minimum_retention_years: int


class AccountSettingsUpdateSchema(Schema):
    account_deletion_period: int = 3 * 365
    account_warning_period: int = 7
    attendee_retention_years: int = 5
    payment_retention_years: int = 5


class SiteSettingsSchema(Schema):
    site_name: str
    site_description: str
    site_keywords: str


class SiteSettingsUpdateSchema(Schema):
    site_name: str = "IEUM"
    site_description: str = "An open-source conference management system for organizing scientific conferences. Manage event registrations, abstract submissions, and attendee workflows seamlessly."
    site_keywords: str = "conference management, event registration, abstract submission, scientific conference, academic event"


class PaymentSettingsSchema(Schema):
    """Which gateway handles each payment category"""
    domestic_provider: str
    international_provider: str


class PaymentSettingsUpdateSchema(Schema):
    domestic_provider: str = "toss"
    international_provider: str = "paypal"


class RegistrationHistorySchema(Schema):
    id: int
    registration_date: str
    event_id: int
    event_name: str
    start_date: str
    end_date: str
    venue: str
    venue_ko: str
    organizers_en: str
    organizers_ko: str
    attendee_name: str
    attendee_institute: str
    registration_fee: int
    payment_status: str  # 'free', 'completed', 'pending', 'cancelled'
    is_attended: bool


class EventPaymentSchema(Schema):
    """Schema for event admin to view payments"""
    id: int
    number: str
    checkout_date: str
    amount: int
    status: str
    payment_type: str
    # Which gateway took the money. payment_type alone cannot say: Toss and
    # NicePay both record a card payment as '카드'.
    provider: str = "toss"
    manual_payment_type: str = ""  # For 직접입력: card, transfer, cash
    note: str
    attendee_id: Optional[int] = None
    # Set instead of attendee_id for a walk-in paid at the desk.
    onsite_attendee_id: Optional[int] = None
    # The receipt link's key (/receipt/t/<token>), which the admin opens the
    # receipt by, and sends it from.
    receipt_token: str = ""
    # A walk-in's desk payment, which the admin may edit and delete outright.
    is_desk: bool = False
    # When it was paid, in the business's timezone, as the edit form takes it.
    paid_at: str = ""
    attendee_name: str
    attendee_name_ko: str
    attendee_email: str
    attendee_institute: str
    attendee_institute_ko: str
    # Manual transaction details (common)
    supply_amount: int = 0
    vat: int = 0
    # Manual transaction details (card)
    card_type: str = ""
    card_number: str = ""
    approval_number: str = ""
    installment: str = ""
    # Manual transaction details (transfer)
    transaction_datetime: str = ""
    transaction_description: str = ""


class PaymentCreateSchema(Schema):
    """Schema for creating a new manual payment (직접입력): for a registration
    still unpaid (`attendee_id`) or a walk-in paid at the desk
    (`onsite_attendee_id`) - exactly one of the two."""
    attendee_id: Optional[int] = None
    onsite_attendee_id: Optional[int] = None
    amount: int
    order_id: str  # Generated by frontend
    payment_type: str  # card, transfer, cash
    note: str = ""
    # When a walk-in paid at the desk, as typed (business timezone) - a
    # payment entered afterwards still dates its receipt right. Blank: now.
    paid_at: str = ""
    # Common fields
    supply_amount: int = 0
    vat: int = 0
    # Card-specific fields (optional)
    card_type: str = ""
    card_number: str = ""
    approval_number: str = ""
    installment: str = "single"
    # Transfer-specific fields (optional)
    transaction_datetime: str = ""  # ISO datetime string
    transaction_description: str = ""


class PaymentUpdateSchema(Schema):
    """Everything about a desk payment an admin may correct: what was taken,
    how, and when. Times are as typed, in the business's timezone."""
    amount: int
    payment_type: str  # card, transfer, cash
    paid_at: str = ""
    note: str = ""
    supply_amount: int = 0
    vat: int = 0
    card_type: str = ""
    card_number: str = ""
    approval_number: str = ""
    installment: str = "single"
    transaction_datetime: str = ""
    transaction_description: str = ""


class PaymentNoteUpdateSchema(Schema):
    """Schema for updating payment note"""
    note: str


class PaymentCancelSchema(Schema):
    """Schema for cancelling a payment"""
    cancel_reason: str = "관리자 취소"


class TossPaymentConfirmSchema(Schema):
    """Schema for confirming Toss payment"""
    paymentKey: str
    orderId: str
    amount: int
    eventId: int  # Event ID for which payment is being made


class PayPalCreateOrderSchema(Schema):
    """Schema for creating PayPal order"""
    eventId: int
    amount: int  # Amount in KRW


class PayPalCaptureOrderSchema(Schema):
    """Schema for capturing PayPal order"""
    orderId: str  # PayPal order ID
    eventId: int


class NicePayPrepareSchema(Schema):
    """Schema for preparing a NicePay authenticated payment"""
    eventId: int
    payMethod: str = "CARD"  # CARD / BANK / CELLPHONE


class NicePayPrepareResponseSchema(Schema):
    """Payment window parameters returned to the client for goPay()"""
    code: str
    jsSdkUrl: str
    returnUrl: str
    params: dict


class PrivacyPolicySchema(Schema):
    """Schema for privacy policy (rendered content)"""
    content_en: str
    content_ko: str
    updated_at: str


class PrivacyPolicyAdminSchema(Schema):
    """Schema for privacy policy admin (raw content for editing)"""
    content_en: str
    content_ko: str
    updated_at: str


class PrivacyPolicyUpdateSchema(Schema):
    """Schema for updating privacy policy"""
    content_en: str
    content_ko: str


class TermsOfServiceSchema(Schema):
    """Schema for terms of service (rendered content)"""
    content_en: str
    content_ko: str
    updated_at: str


class TermsOfServiceAdminSchema(Schema):
    """Schema for terms of service admin (raw content for editing)"""
    content_en: str
    content_ko: str
    updated_at: str


class TermsOfServiceUpdateSchema(Schema):
    """Schema for updating terms of service"""
    content_en: str
    content_ko: str

class ApiKeySchema(Schema):
    """API key metadata. The secret itself is never returned — only its prefix."""
    id: int
    name: str
    prefix: str
    user_id: int
    # Who the key acts as, so the table can name them without the account list.
    user_email: str = ''
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None

    @staticmethod
    def resolve_user_email(key) -> str:
        return key.user.email if key.user_id else ''


# ── Pages ───────────────────────────────────────────────────────────────────
# Every paginated list answers {items, total, offset, limit}; `counts` and
# `summary` are figures over the whole list, before the search narrows it, for
# the filter chips and totals a table shows above its rows.

class AttendeePageSchema(Schema):
    items: List[AttendeeSchema]
    total: int
    offset: int
    limit: int
    counts: dict = {}


class AbstractPageSchema(Schema):
    items: List[AbstractShortSchema]
    total: int
    offset: int
    limit: int
    counts: dict = {}


class OnSiteAttendeePageSchema(Schema):
    items: List[OnSiteAttendeeSchema]
    total: int
    offset: int
    limit: int
    counts: dict = {}


class EventPaymentPageSchema(Schema):
    items: List[EventPaymentSchema]
    total: int
    offset: int
    limit: int
    summary: dict = {}


class EventAdminPageSchema(Schema):
    items: List[EventAdminSchema]
    total: int
    offset: int
    limit: int


class InstitutionPageSchema(Schema):
    items: List[InstitutionSchema]
    total: int
    offset: int
    limit: int
