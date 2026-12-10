<script>
    import { Spinner, Tooltip } from '$lib/components/ui';
    import { ChevronRight, Search } from '@lucide/svelte';
    import * as m from '$lib/paraglide/messages.js';
    import { getDisplayVenue, getDisplayOrganizers } from '$lib/utils.js';
    import { CATEGORIES, STATUS_META, categoryMeta, eventStatus, formatMonthDay } from '$lib/eventDisplay.js';
    import { goto } from '$app/navigation';
    import { page } from '$app/stores';
    import { onMount } from 'svelte';
    import EventCover from '$lib/components/EventCover.svelte';
    import FeaturedCarousel from '$lib/components/FeaturedCarousel.svelte';

    let { data } = $props();

    // Events state - accumulate results for infinite scroll
    let allEvents = $state([]);
    let total = $state(0);
    let currentOffset = $state(0);
    let hasMore = $derived(allEvents.length < total);
    let navigating = $state(false);

    // What the first page carries for the page around the list. Kept between
    // pages: later pages do not repeat it.
    let featured = $state([]);
    let years = $state([]);
    let counts = $state({});

    // Initialize filter state from URL
    const params = $page.url.searchParams;
    let searchKeyword = $state(params.get('search') || '');
    let selectedYear = $state(params.get('year') || 'all');
    let selectedCategory = $state(params.get('category') || 'all');
    let selectedStatus = $state(
        params.get('status') || (params.get('showOnlyOpen') === 'true' ? 'open' : 'all')
    );

    let searchTimer;

    $effect(() => {
        const d = data.eventsData;
        if (!d) return;
        const newOffset = parseInt($page.url.searchParams.get('offset') || '0');
        if (newOffset === 0) {
            allEvents = d.events || [];
        } else {
            const existingIds = new Set(allEvents.map(e => e.id));
            allEvents = [...allEvents, ...(d.events || []).filter(e => !existingIds.has(e.id))];
        }
        total = d.total || 0;
        currentOffset = newOffset + (d.events?.length || 0);
        if (d.counts) {
            featured = d.featured ?? [];
            years = d.years ?? [];
            counts = d.counts;
        }
    });

    const filtersActive = $derived(
        !!searchKeyword.trim() || selectedYear !== 'all' || selectedCategory !== 'all' || selectedStatus !== 'all'
    );
    // The carousel introduces the whole listing; it would only get in the
    // way of a search or a filtered view.
    const showFeatured = $derived(featured.length > 0 && !filtersActive);

    // Categories with at least one event, in a fixed order; all of them until
    // the counts arrive.
    const categoryChips = $derived(
        counts.total ? CATEGORIES.filter(c => counts[c]) : CATEGORIES
    );

    function updateURL(reset = false) {
        const next = new URLSearchParams();
        next.set('offset', reset ? '0' : currentOffset.toString());
        if (selectedYear !== 'all') next.set('year', selectedYear);
        if (selectedCategory !== 'all') next.set('category', selectedCategory);
        if (selectedStatus !== 'all') next.set('status', selectedStatus);
        if (searchKeyword.trim()) next.set('search', searchKeyword.trim());

        navigating = true;
        goto(`?${next.toString()}`, {
            keepFocus: true,
            noScroll: true,
            replaceState: !reset
        }).finally(() => {
            navigating = false;
        });
    }

    function handleSearchInput() {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => updateURL(true), 500);
    }

    function submitSearch(e) {
        e.preventDefault();
        clearTimeout(searchTimer);
        updateURL(true);
    }

    function pick(kind, value) {
        if (kind === 'year') selectedYear = selectedYear === value ? 'all' : value;
        if (kind === 'category') selectedCategory = value;
        if (kind === 'status') selectedStatus = value;
        updateURL(true);
    }

    function clearFilters() {
        searchKeyword = '';
        selectedYear = 'all';
        selectedCategory = 'all';
        selectedStatus = 'all';
        updateURL(true);
    }

    function loadMore() {
        if (navigating || !hasMore) return;
        updateURL(false);
    }

    onMount(() => {
        const onScroll = () => {
            if (navigating || !hasMore) return;
            const el = document.documentElement;
            if ((window.scrollY + window.innerHeight) / el.scrollHeight > 0.8) loadMore();
        };
        window.addEventListener('scroll', onScroll, { passive: true });
        return () => {
            window.removeEventListener('scroll', onScroll);
            clearTimeout(searchTimer);
        };
    });

    // Highlight matched text in search results. Rendered with {@html}, so
    // everything drawn from event data is escaped first.
    const escapeHtml = (value) =>
        String(value ?? '').replace(/[&<>"']/g, (c) =>
            ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]
        );

    function highlightText(text, keyword) {
        const safe = escapeHtml(text);
        const trimmed = keyword?.trim();
        if (!trimmed) return safe;
        const needle = escapeHtml(trimmed).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        return safe.replace(new RegExp(`(${needle})`, 'gi'), '<mark class="bg-[#FFF1B8] text-inherit">$1</mark>');
    }

    // The list in years, newest first, as it arrives - the API already sorts
    // it by start date.
    const byYear = $derived.by(() => {
        const groups = [];
        for (const e of allEvents) {
            const y = e.start_date.slice(0, 4);
            if (groups.at(-1)?.year !== y) groups.push({ year: y, events: [] });
            groups.at(-1).events.push(e);
        }
        return groups;
    });

    // Underlined text tabs: the active one carries the action colour.
    const tab = 'relative shrink-0 whitespace-nowrap py-3 text-[0.9375rem] transition-colors focus:outline-none focus-visible:text-primary-700 after:absolute after:inset-x-0 after:-bottom-px after:h-0.5';
    const tabOn = 'font-bold text-[#13213A] after:bg-primary-700';
    const tabOff = 'text-[#5B6676] hover:text-[#13213A] after:bg-transparent hover:after:bg-[#B5BCC6]';
</script>

<svelte:head>
    <title>{m.events_browse()} | {data.site_settings?.site_name ?? 'IEUM'}</title>
</svelte:head>

<div class="bg-white">
    <!-- ───────────── Title, search, filters ───────────── -->
    <section class="container mx-auto px-4 pt-10 sm:px-7 sm:pt-14">
        <div class="grid gap-8 lg:grid-cols-[minmax(0,1fr)_minmax(0,30rem)] lg:items-end">
            <div>
                <h1 class="text-[2.25rem] font-bold leading-[1.1] tracking-[-0.03em] text-[#13213A] sm:text-5xl">
                    {data.site_settings?.site_name || m.events_browse()}
                </h1>
                <p class="mt-4 max-w-[36rem] text-[1.0625rem] font-light leading-relaxed text-[#5B6676]">
                    {data.site_settings?.site_description || m.events_discover()}
                </p>
            </div>
            <form role="search" onsubmit={submitSearch} class="flex h-12 items-stretch rounded-md border border-[#13213A] focus-within:ring-2 focus-within:ring-primary-200">
                <label class="flex min-w-0 flex-1 items-center gap-2.5 pl-4">
                    <Search class="h-[1.125rem] w-[1.125rem] shrink-0 text-[#5B6676]" />
                    <span class="sr-only">{m.events_search()}</span>
                    <input
                        type="search"
                        bind:value={searchKeyword}
                        oninput={handleSearchInput}
                        placeholder={m.events_searchPlaceholder()}
                        class="w-full min-w-0 border-0 bg-transparent p-0 text-[0.9375rem] text-[#13213A] placeholder:text-[#8B95A3] focus:ring-0"
                    />
                </label>
                <button type="submit" class="shrink-0 rounded-r-[5px] bg-[#13213A] px-6 text-[0.9375rem] font-bold text-white transition-colors hover:bg-primary-700">
                    {m.events_search()}
                </button>
            </form>
        </div>

        <!-- category and year: one rule underneath both -->
        <div class="mt-10 flex flex-col border-b border-[#D9DEE5] sm:flex-row sm:items-end sm:justify-between sm:gap-8">
            <div class="-mb-px flex gap-6 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
                <button type="button" class="{tab} {selectedCategory === 'all' ? tabOn : tabOff}" aria-pressed={selectedCategory === 'all'} onclick={() => pick('category', 'all')}>
                    {m.search_all()}{#if counts.total}<span class="ml-1.5 text-sm font-normal tabular-nums text-[#8B95A3]">{counts.total}</span>{/if}
                </button>
                {#each categoryChips as c}
                    <button type="button" class="{tab} {selectedCategory === c ? tabOn : tabOff}" aria-pressed={selectedCategory === c} onclick={() => pick('category', c)}>
                        {categoryMeta(c).label()}{#if counts[c]}<span class="ml-1.5 text-sm font-normal tabular-nums text-[#8B95A3]">{counts[c]}</span>{/if}
                    </button>
                {/each}
            </div>
            {#if years.length > 0}
                <!-- the selected year again shows every year -->
                <div class="-mb-px flex gap-5 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" aria-label={m.events_year()}>
                    {#each years as y}
                        <button type="button" class="{tab} tabular-nums {selectedYear === String(y) ? tabOn : tabOff}" aria-pressed={selectedYear === String(y)} onclick={() => pick('year', String(y))}>
                            {y}
                        </button>
                    {/each}
                </div>
            {/if}
        </div>
    </section>

    <!-- ───────────── Events running or to come ───────────── -->
    {#if showFeatured}
        <section class="container mx-auto px-4 sm:px-7">
            <FeaturedCarousel events={featured} />
        </section>
    {/if}

    <!-- ───────────── Event list ───────────── -->
    <section class="container mx-auto px-4 pb-8 pt-14 sm:px-7">
        <div class="flex flex-col gap-2 border-b-2 border-[#13213A] sm:flex-row sm:items-end sm:justify-between sm:gap-8">
            <div class="flex items-baseline gap-4 pb-3">
                <h2 class="text-2xl font-bold tracking-[-0.02em] text-[#13213A]">{m.events_browse()}</h2>
                <p class="hidden text-[0.9375rem] font-light text-[#5B6676] md:block">{m.events_discover()}</p>
            </div>
            <div class="-mb-0.5 flex gap-6 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" aria-label={m.events_status()}>
                <button type="button" class="{tab} {selectedStatus === 'all' ? tabOn : tabOff}" aria-pressed={selectedStatus === 'all'} onclick={() => pick('status', 'all')}>
                    {m.search_all()}
                </button>
                {#each ['open', 'closing', 'ended'] as s}
                    <button type="button" class="{tab} inline-flex items-center gap-1.5 {selectedStatus === s ? tabOn : tabOff}" aria-pressed={selectedStatus === s} onclick={() => pick('status', s)}>
                        <span class="h-1.5 w-1.5 rounded-full {STATUS_META[s].dot}"></span>{STATUS_META[s].label()}
                    </button>
                {/each}
            </div>
        </div>

        {#if navigating && allEvents.length === 0}
            <div class="py-20 text-center">
                <Spinner size="10" />
                <p class="mt-4 text-[#5B6676]">{m.home_loadingEvents()}</p>
            </div>
        {:else if allEvents.length === 0}
            <div class="border-b border-[#D9DEE5] py-16 text-center">
                <p class="text-lg font-bold text-[#13213A]">{m.events_noResults()}</p>
                <p class="mt-2 text-[#5B6676]">{m.events_noResultsDesc()}</p>
                {#if filtersActive}
                    <button type="button" onclick={clearFilters} class="mt-6 h-10 rounded-md border border-[#13213A] px-5 text-sm font-bold text-[#13213A] transition-colors hover:bg-[#13213A] hover:text-white">
                        {m.events_clearFilters()}
                    </button>
                {/if}
            </div>
        {:else}
            {#each byYear as group (group.year)}
                <div class="grid border-b border-[#D9DEE5] md:grid-cols-[6rem_minmax(0,1fr)]">
                    <h3 class="pt-5 text-[0.9375rem] font-bold tabular-nums text-[#13213A] md:pt-6">{group.year}</h3>
                    <ol>
                        {#each group.events as event (event.id)}
                            {@const status = eventStatus(event)}
                            {@const ended = status === 'ended'}
                            <li class="border-[#E7EBF0] [&:not(:last-child)]:border-b">
                                <a href="/event/{event.id}" class="group grid grid-cols-[4.5rem_minmax(0,1fr)] items-start gap-x-4 gap-y-2 py-5 sm:grid-cols-[6.5rem_6rem_minmax(0,1fr)_auto] sm:items-center sm:gap-x-6">
                                    <!-- dates -->
                                    <div class="tabular-nums {ended ? 'text-[#8B95A3]' : 'text-[#13213A]'}">
                                        <span class="block text-xl font-light leading-tight tracking-[-0.02em] sm:text-2xl">{formatMonthDay(event.start_date)}</span>
                                        {#if event.end_date !== event.start_date}
                                            <span class="block text-sm text-[#8B95A3]">– {formatMonthDay(event.end_date)}</span>
                                        {/if}
                                    </div>
                                    <EventCover event={event} class="hidden aspect-[4/3] w-24 rounded sm:block {ended ? 'opacity-60 grayscale' : ''}" />
                                    <!-- what and where -->
                                    <div class="min-w-0">
                                        <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[0.8125rem]">
                                            <span class="font-bold text-[#5B6676]">{categoryMeta(event.category).label()}</span>
                                            {#if event.is_invitation_only}
                                                <span id="invitation-badge-{event.id}" class="font-bold text-[#C2570C]">{m.eventStatus_invitationOnly()}</span>
                                                <Tooltip triggeredBy="#invitation-badge-{event.id}" placement="top">{m.eventStatus_invitationOnlyTooltip()}</Tooltip>
                                            {/if}
                                            {#if !event.published}
                                                <span id="draft-badge-{event.id}" class="font-bold text-[#8B95A3]">{m.eventStatus_draft()}</span>
                                                <Tooltip triggeredBy="#draft-badge-{event.id}" placement="top">{m.eventStatus_draftTooltip()}</Tooltip>
                                            {/if}
                                            <span class="inline-flex items-center gap-1.5 font-bold sm:hidden {STATUS_META[status].text}">
                                                <span class="h-1.5 w-1.5 rounded-full {STATUS_META[status].dot}"></span>{STATUS_META[status].label()}
                                            </span>
                                        </div>
                                        <h4 class="mt-1 text-[1.0625rem] font-bold leading-snug decoration-1 underline-offset-4 group-hover:underline {ended ? 'text-[#5B6676]' : 'text-[#13213A]'}">
                                            {@html highlightText(event.name, searchKeyword)}
                                        </h4>
                                        <p class="mt-1 truncate text-sm text-[#5B6676]">
                                            {@html highlightText(getDisplayVenue(event), searchKeyword)}
                                            {#if searchKeyword.trim() && getDisplayOrganizers(event)}
                                                <span class="ml-3">{@html highlightText(getDisplayOrganizers(event), searchKeyword)}</span>
                                            {/if}
                                        </p>
                                    </div>
                                    <!-- status -->
                                    <div class="hidden items-center gap-3 sm:flex">
                                        <span class="inline-flex items-center gap-1.5 whitespace-nowrap text-sm font-bold {STATUS_META[status].text}">
                                            <span class="h-1.5 w-1.5 rounded-full {STATUS_META[status].dot}"></span>{STATUS_META[status].label()}
                                        </span>
                                        <ChevronRight class="h-4 w-4 text-[#B5BCC6] transition-colors group-hover:text-[#13213A]" />
                                    </div>
                                </a>
                            </li>
                        {/each}
                    </ol>
                </div>
            {/each}

            {#if navigating}
                <div class="py-8 text-center">
                    <Spinner size="6" />
                    <p class="mt-2 text-sm text-[#5B6676]">{m.home_loadingMoreEvents()}</p>
                </div>
            {:else if hasMore}
                <div class="py-8 text-center">
                    <button type="button" onclick={loadMore} class="text-sm text-[#5B6676] hover:text-[#13213A]">{m.home_scrollForMore()}</button>
                </div>
            {/if}
        {/if}
    </section>
</div>
