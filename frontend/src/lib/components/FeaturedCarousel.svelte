<script>
    // The events still running or to come, one at a time, moving on by
    // themselves. Slides sit in a scroll-snap track, so a phone swipes them
    // natively. Below them a strip names every event with its date; the active
    // entry's top rule fills over AUTOPLAY_MS and the fill's end advances the
    // carousel, so pausing - pointer over it, focus inside it, tab hidden -
    // simply pauses that animation. Nothing moves on its own under
    // prefers-reduced-motion.
    import { onMount } from 'svelte';
    import * as m from '$lib/paraglide/messages.js';
    import { languageTag } from '$lib/paraglide/runtime.js';
    import { getDisplayVenue, getDisplayOrganizers, getCategoryLabel } from '$lib/utils.js';
    import {
        STATUS_META, categoryMeta, daysUntil, eventStatus, formatDayPill, formatFee, formatMonthDay,
        isAbstractOpen, isEventEnded, isRegistrationOpen
    } from '$lib/eventDisplay.js';
    import EventCover from '$lib/components/EventCover.svelte';

    let { events = [] } = $props();

    const AUTOPLAY_MS = 6000;

    let track = $state(null);
    let index = $state(0);
    let hovered = $state(false);
    let focused = $state(false);
    let hidden = $state(false);
    let reducedMotion = $state(false);

    const many = $derived(events.length > 1);
    const playing = $derived(many && !reducedMotion);
    const paused = $derived(hovered || focused || hidden);

    onMount(() => {
        const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
        reducedMotion = mq.matches;
        const onMotion = (e) => (reducedMotion = e.matches);
        const onVisibility = () => (hidden = document.hidden);
        mq.addEventListener('change', onMotion);
        document.addEventListener('visibilitychange', onVisibility);
        return () => {
            mq.removeEventListener('change', onMotion);
            document.removeEventListener('visibilitychange', onVisibility);
        };
    });

    // While goTo's smooth scroll passes over the slides in between, the scroll
    // position says nothing about where it is going; ignore it until it lands.
    let steeringUntil = 0;

    function goTo(i) {
        if (!track || !events.length) return;
        const n = (i + events.length) % events.length;
        steeringUntil = Date.now() + 900;
        track.scrollTo({ left: n * track.clientWidth, behavior: reducedMotion ? 'auto' : 'smooth' });
        index = n;
    }

    // A swipe lands on a slide: follow it, so the strip agrees.
    function onScroll() {
        if (!track || Date.now() < steeringUntil) return;
        const i = Math.round(track.scrollLeft / track.clientWidth);
        if (i !== index && i >= 0 && i < events.length) index = i;
    }

    function onFocusOut(e) {
        if (!e.currentTarget.contains(e.relatedTarget)) focused = false;
    }

    function dDay(dateStr) {
        const n = daysUntil(dateStr);
        if (n === null || n < 0) return '';
        return n === 0 ? 'D-Day' : `D-${n}`;
    }

    // An event's key dates, soonest first.
    function keyDates(e) {
        const rows = [];
        if (e.registration_deadline) rows.push({ date: e.registration_deadline, label: m.events_registrationDeadline() });
        if (e.accepts_abstract && e.abstract_deadline && e.abstract_submission_type === 'internal') {
            rows.push({ date: e.abstract_deadline, label: m.eventDetail_abstractDeadline() });
        }
        rows.push({ date: e.start_date, end: e.end_date !== e.start_date ? e.end_date : null, label: m.eventDetail_eventDates() });
        return rows.sort((a, b) => a.date.localeCompare(b.date));
    }

    const fees = (e) =>
        (e.registration_categories ?? []).map(c => ({ label: getCategoryLabel(c, languageTag()), amount: formatFee(c.fee || 0) }));

    const languagesOf = (e) =>
        (e.main_languages ?? []).map(l => (l === 'ko' ? m.language_korean() : m.language_english())).join(', ');

    const external = (e) => e.abstract_submission_type === 'external';

    const btn = 'inline-flex h-11 items-center justify-center whitespace-nowrap rounded-md px-5 text-[0.9375rem] font-bold transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-primary-300 focus-visible:ring-offset-2';
</script>

<div
    class="relative"
    aria-roledescription="carousel"
    role="region"
    onmouseenter={() => (hovered = true)}
    onmouseleave={() => (hovered = false)}
    onfocusin={() => (focused = true)}
    onfocusout={onFocusOut}
>
    <div
        bind:this={track}
        onscroll={onScroll}
        class="flex snap-x snap-mandatory overflow-x-auto overscroll-x-contain [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
    >
        {#each events as f, i (f.id)}
            {@const status = eventStatus(f)}
            {@const feeRows = fees(f)}
            <article
                class="w-full shrink-0 snap-start snap-always"
                aria-roledescription="slide"
                aria-label="{i + 1} / {events.length}"
                aria-hidden={i !== index}
                inert={i !== index}
            >
                <div class="grid h-full lg:grid-cols-[minmax(0,19rem)_minmax(0,1fr)] xl:grid-cols-[minmax(0,21rem)_minmax(0,1fr)_minmax(0,18rem)]">
                    <!-- cover -->
                    <a href="/event/{f.id}" tabindex="-1" class="block self-start pb-6 pt-6 lg:py-8 lg:pr-8">
                        <EventCover event={f} variant="feature" class="aspect-[16/9] w-full rounded-md lg:aspect-square {status === 'ended' ? 'grayscale' : ''}" />
                    </a>

                    <!-- what, when, where -->
                    <div class="flex min-w-0 flex-col border-[#D9DEE5] pb-8 lg:border-l lg:py-8 lg:pl-8 xl:pr-8">
                        <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
                            <span class="font-bold text-[#5B6676]">{categoryMeta(f.category).label()}</span>
                            <span class="inline-flex items-center gap-1.5 font-bold {STATUS_META[status].text}">
                                <span class="h-1.5 w-1.5 rounded-full {STATUS_META[status].dot}"></span>{STATUS_META[status].label()}
                            </span>
                            {#if f.is_invitation_only}<span class="font-bold text-[#C2570C]">{m.eventStatus_invitationOnly()}</span>{/if}
                            {#if !f.published}<span class="font-bold text-[#8B95A3]">{m.eventStatus_draft()}</span>{/if}
                        </div>

                        <h2 class="mt-3 text-2xl font-bold leading-[1.25] tracking-[-0.02em] text-[#13213A] sm:text-[1.875rem]">
                            <a href="/event/{f.id}" class="decoration-2 underline-offset-4 hover:underline">{f.name}</a>
                        </h2>

                        <p class="mt-4 flex flex-wrap items-baseline gap-x-3 text-[#13213A]">
                            <span class="text-4xl font-light tabular-nums tracking-[-0.03em] sm:text-[2.75rem]">
                                {formatMonthDay(f.start_date)}{#if f.end_date !== f.start_date}<span class="px-2 text-[#B5BCC6]">–</span>{formatMonthDay(f.end_date)}{/if}
                            </span>
                            <span class="text-[0.9375rem] text-[#5B6676]">{f.start_date.slice(0, 4)}</span>
                        </p>

                        <dl class="mt-6 grid grid-cols-[auto_minmax(0,1fr)] border-t border-[#D9DEE5] text-[0.9375rem] [&>div]:contents [&_dd]:border-b [&_dd]:border-[#E7EBF0] [&_dd]:py-2.5 [&_dt]:border-b [&_dt]:border-[#E7EBF0] [&_dt]:py-2.5 [&_dt]:pr-6">
                            <div><dt class="text-[#5B6676]">{m.events_location()}</dt><dd class="text-[#13213A]">{getDisplayVenue(f)}</dd></div>
                            {#if getDisplayOrganizers(f)}
                                <div><dt class="text-[#5B6676]">{m.events_organizer()}</dt><dd class="text-[#13213A]">{getDisplayOrganizers(f)}</dd></div>
                            {/if}
                            <div>
                                <dt class="text-[#5B6676]">{m.eventDetail_registrationFee()}</dt>
                                <dd class="flex flex-wrap gap-x-5 gap-y-0.5 text-[#13213A]">
                                    {#if feeRows.length > 0}
                                        {#each feeRows as fee}<span>{fee.label} <span class="font-bold tabular-nums">{fee.amount}</span></span>{/each}
                                    {:else}
                                        <span class="font-bold">{m.eventDetail_registrationFeeFree()}</span>
                                    {/if}
                                </dd>
                            </div>
                            {#if f.main_languages?.length}
                                <div><dt class="text-[#5B6676]">{m.events_mainLanguages()}</dt><dd class="text-[#13213A]">{languagesOf(f)}</dd></div>
                            {/if}
                        </dl>

                        <div class="flex flex-col gap-2 pt-6 sm:flex-row sm:flex-wrap lg:mt-auto">
                            {#if isRegistrationOpen(f) && !isEventEnded(f)}
                                <a href="/event/{f.id}/register" class="{btn} bg-primary-700 text-white hover:bg-primary-800">{m.eventRegister_register()}</a>
                            {/if}
                            <a href="/event/{f.id}" class="{btn} border border-[#13213A] text-[#13213A] hover:bg-[#13213A] hover:text-white">{m.common_viewDetails()}</a>
                            {#if isAbstractOpen(f)}
                                <a
                                    href={external(f) ? f.external_abstract_url : `/event/${f.id}/abstract`}
                                    target={external(f) ? '_blank' : undefined}
                                    rel={external(f) ? 'noopener noreferrer' : undefined}
                                    class="{btn} border border-[#D9DEE5] text-[#13213A] hover:border-[#13213A]"
                                >{m.eventDetail_submitAbstract()}</a>
                            {/if}
                        </div>
                    </div>

                    <!-- key dates; on phones the large dates above say enough -->
                    <aside class="hidden border-[#D9DEE5] sm:block sm:border-t sm:py-6 lg:col-span-2 xl:col-span-1 xl:border-t-0 xl:border-l xl:py-8 xl:pl-8">
                        <h3 class="text-[0.9375rem] font-bold text-[#13213A]">{m.events_dates()}</h3>
                        <ol class="mt-3 grid sm:grid-cols-3 xl:grid-cols-1 xl:border-t xl:border-[#D9DEE5]">
                            {#each keyDates(f) as row}
                                <li class="border-[#E7EBF0] py-3 sm:border-l sm:pl-4 sm:first:border-l-0 sm:first:pl-0 xl:border-b xl:border-l-0 xl:pl-0">
                                    <div class="flex items-baseline justify-between gap-3">
                                        <span class="text-sm text-[#5B6676]">{row.label}</span>
                                        {#if dDay(row.date)}<span class="text-sm font-bold tabular-nums text-primary-700">{dDay(row.date)}</span>{/if}
                                    </div>
                                    <p class="mt-0.5 text-[1.0625rem] font-bold tabular-nums text-[#13213A]">
                                        {formatDayPill(row.date)}{#if row.end}<span class="font-normal text-[#B5BCC6]"> – </span>{formatDayPill(row.end)}{/if}
                                    </p>
                                </li>
                            {/each}
                        </ol>
                    </aside>
                </div>
            </article>
        {/each}
    </div>

    {#if many}
        <!-- every event in the carousel, by date; the active one's rule fills -->
        <ol class="flex overflow-x-auto border-t border-[#D9DEE5] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
            {#each events as f, i (f.id)}
                <li class="min-w-[11rem] flex-1 sm:min-w-[12.5rem]">
                    <button
                        type="button"
                        onclick={() => goTo(i)}
                        aria-current={i === index ? 'true' : undefined}
                        aria-label="{i + 1} / {events.length}"
                        class="group relative block w-full py-3 pr-4 text-left focus:outline-none focus-visible:bg-primary-50"
                    >
                        <span class="absolute inset-x-0 -top-px h-0.5 {i === index ? 'bg-[#D9DEE5]' : 'bg-transparent group-hover:bg-[#B5BCC6]'}">
                            {#if i === index}
                                {#key index}
                                    <span
                                        class="absolute inset-y-0 left-0 bg-primary-700 {playing ? 'carousel-progress' : 'w-full'}"
                                        style:animation-duration="{AUTOPLAY_MS}ms"
                                        style:animation-play-state={paused ? 'paused' : 'running'}
                                        onanimationend={() => goTo(index + 1)}
                                    ></span>
                                {/key}
                            {/if}
                        </span>
                        <span class="block text-xs tabular-nums {i === index ? 'text-primary-700' : 'text-[#8B95A3]'}">{formatMonthDay(f.start_date)}</span>
                        <span class="mt-0.5 block truncate text-sm {i === index ? 'font-bold text-[#13213A]' : 'text-[#5B6676] group-hover:text-[#13213A]'}">{f.name}</span>
                    </button>
                </li>
            {/each}
        </ol>
    {/if}
</div>

<style>
    .carousel-progress {
        width: 0;
        animation-name: carousel-fill;
        animation-timing-function: linear;
        animation-fill-mode: forwards;
    }
    @keyframes carousel-fill {
        to { width: 100%; }
    }
</style>
