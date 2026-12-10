// How an event presents itself in the public listing: its category's label,
// colours and icon, and where it stands - registration open, closing soon,
// closed, or over. The backend's `status` filter (api/events) uses the same
// rules, so a chip and the cards it filters always agree.
import * as m from '$lib/paraglide/messages.js';
import { languageTag } from '$lib/paraglide/runtime.js';
import { FlaskConical, Laptop, Mic, Presentation, Users } from '@lucide/svelte';

export const CLOSING_SOON_DAYS = 7;

export const CATEGORIES = ['symposium', 'conference', 'hackathon', 'workshop', 'meeting'];

const CATEGORY_META = {
    symposium: {
        label: () => m.eventCategory_symposium(),
        badge: 'bg-violet-100 text-violet-700',
        cover: 'from-indigo-500 via-blue-600 to-blue-800',
        icon: Presentation,
    },
    conference: {
        label: () => m.eventCategory_conference(),
        badge: 'bg-indigo-100 text-indigo-700',
        cover: 'from-sky-500 via-blue-600 to-indigo-700',
        icon: Mic,
    },
    hackathon: {
        label: () => m.eventCategory_hackathon(),
        badge: 'bg-emerald-100 text-emerald-700',
        cover: 'from-slate-700 via-slate-800 to-slate-950',
        icon: Laptop,
    },
    workshop: {
        label: () => m.eventCategory_workshop(),
        badge: 'bg-amber-100 text-amber-700',
        cover: 'from-cyan-500 via-teal-600 to-emerald-700',
        icon: FlaskConical,
    },
    meeting: {
        label: () => m.eventCategory_meeting(),
        badge: 'bg-slate-100 text-slate-700',
        cover: 'from-slate-400 via-slate-500 to-slate-700',
        icon: Users,
    },
};

export function categoryMeta(category) {
    return CATEGORY_META[category] ?? CATEGORY_META.conference;
}

// UTC, as the backend's filters count days.
export function today() {
    return new Date().toISOString().split('T')[0];
}

export function isEventEnded(event) {
    return !!event.end_date && event.end_date < today();
}

export function isRegistrationOpen(event) {
    return !event.registration_deadline || event.registration_deadline >= today();
}

export function daysUntil(dateStr) {
    if (!dateStr) return null;
    const ms = new Date(dateStr + 'T00:00:00Z') - new Date(today() + 'T00:00:00Z');
    return Math.round(ms / 86400000);
}

export function isClosingSoon(event) {
    const days = daysUntil(event.registration_deadline);
    return days !== null && days > 0 && days <= CLOSING_SOON_DAYS;
}

/** 'ended' | 'closed' | 'closing' | 'open' */
export function eventStatus(event) {
    if (isEventEnded(event)) return 'ended';
    if (!isRegistrationOpen(event)) return 'closed';
    if (isClosingSoon(event)) return 'closing';
    return 'open';
}

export const STATUS_META = {
    open: { label: () => m.events_registrationOpen(), badge: 'bg-green-100 text-green-700', text: 'text-[#0F8A5F]', dot: 'bg-[#0F8A5F]' },
    closing: { label: () => m.events_registrationClosingSoon(), badge: 'bg-orange-100 text-orange-700', text: 'text-[#C2570C]', dot: 'bg-[#C2570C]' },
    closed: { label: () => m.events_registrationClosed(), badge: 'bg-slate-200 text-slate-600', text: 'text-[#5B6676]', dot: 'bg-[#5B6676]' },
    ended: { label: () => m.events_ended(), badge: 'bg-gray-100 text-gray-500', text: 'text-[#8B95A3]', dot: 'bg-[#B5BCC6]' },
};

/** "12.14" / "Dec 14" - month and day, for date columns and large dates. */
export function formatMonthDay(dateStr) {
    if (!dateStr) return '';
    const [, mm, dd] = dateStr.split('-');
    if (languageTag() === 'ko') return `${mm}.${dd}`;
    return new Date(dateStr + 'T00:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

export function isAbstractOpen(event) {
    if (!event.accepts_abstract || isEventEnded(event)) return false;
    if (event.abstract_submission_type === 'external') return !!event.external_abstract_url;
    return !event.abstract_deadline || event.abstract_deadline >= today();
}

/** "Oct 14 (Wed)" / "10월 14일 (수)" - a single day, for date pills. */
export function formatDayPill(dateStr) {
    if (!dateStr) return '';
    const date = new Date(dateStr + 'T00:00:00');
    const ko = languageTag() === 'ko';
    const day = date.toLocaleDateString(ko ? 'ko-KR' : 'en-US', { month: 'short', day: 'numeric' });
    const weekday = date.toLocaleDateString(ko ? 'ko-KR' : 'en-US', { weekday: 'short' });
    return `${day} (${weekday})`;
}

export function formatFee(fee) {
    if (!fee) return m.eventDetail_registrationFeeFree();
    const amount = fee.toLocaleString('ko-KR', { maximumFractionDigits: 0 });
    return languageTag() === 'ko' ? `${amount} 원` : `KRW ${amount}`;
}
