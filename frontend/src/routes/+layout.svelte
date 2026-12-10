<script>
	import "../app.css";
	let { children, data } = $props();
	import {
		Dropdown,
		DropdownHeader,
		DropdownItem,
		DropdownDivider,
		Spinner,
	} from '$lib/components/ui';
	import { ChevronDown, Globe } from '@lucide/svelte';
	import { onMount } from 'svelte';
	import { browser } from '$app/environment';
	import { page } from '$app/stores';
	import { languageTag, setLanguageTag, onSetLanguageTag } from '$lib/paraglide/runtime.js';
	import * as m from '$lib/paraglide/messages.js';
	import CookieConsent from '$lib/components/CookieConsent.svelte';

	const languages = [
		{ code: 'en', name: 'English' },
		{ code: 'ko', name: '한국어' }
	];

	let currentLanguage = $state(languageTag());

	// Header links. Labels are functions so they follow the language switch.
	const navLinks = [
		{ href: '/', label: () => m.events_browse(), match: (p) => p === '/' || p.startsWith('/event/') },
	];
	const footerLinks = [
		{ href: '/', label: () => m.events_browse() },
		{ href: '/privacy-policy', label: () => m.footer_privacyPolicy() },
		{ href: '/terms-of-service', label: () => m.footer_termsOfService() },
	];
	let profileDropdownOpen = $state(false);
	let languageDropdownOpen = $state(false);
	let isLoading = $state(true);

	const siteName = $derived(data.site_settings?.site_name ?? 'IEUM');
	const eventPreview = $derived(data.event_preview ?? null);
	const eventDescription = $derived.by(() => {
		const e = eventPreview;
		if (!e) return '';
		const when = [e.start_date, e.end_date].filter(Boolean).join(' ~ ');
		return [e.name, when, e.venue].filter(Boolean).join(' | ');
	});

	// /event/12 and its sub-pages all describe one event; name its text file.
	const eventTextUrl = $derived.by(() => {
		const match = $page.url?.pathname?.match(/^\/event\/(\d+)(?:\/|$)/);
		return match ? `/event/${match[1]}/llms.txt` : '';
	});

	onMount(() => {
		// Set up callback to update state when language changes
		onSetLanguageTag((newTag) => {
			currentLanguage = newTag;
		});

		const savedLocale = localStorage.getItem('preferred-locale');

		if (!savedLocale) {
			const browserLanguage = navigator.language.toLowerCase();
			const supportedLanguages = ['en', 'ko'];

			let detectedLanguage = supportedLanguages.find(lang =>
				browserLanguage === lang || browserLanguage.startsWith(lang + '-')
			);

			if (!detectedLanguage) {
				detectedLanguage = 'en';
			}

			setLanguageTag(detectedLanguage);
			localStorage.setItem('preferred-locale', detectedLanguage);
		} else {
			setLanguageTag(savedLocale);
		}

		// Update current language state after setting
		currentLanguage = languageTag();

		// Mark loading as complete
		isLoading = false;
	});

	function switchLanguage(newLocale) {
		setLanguageTag(newLocale);
		localStorage.setItem('preferred-locale', newLocale);
		document.documentElement.lang = newLocale;
	}

	// Compute the next parameter for login/registration
	// If user is on email verification page, redirect to root after login
	let nextPath = $derived(
		$page.url.pathname.includes('/verify-email') ? '/' : $page.url.pathname
	);

	// Check if current page is a receipt page (hide header/footer for printing)
	let isReceiptPage = $derived($page.url.pathname.startsWith('/receipt/'));

	// Business details card issuers require to be published as text in the
	// footer (상호명 / 사업자등록번호 / 대표자명 / 사업장주소 / 전화번호).
	// English visitors get the translated value when one has been entered,
	// falling back to the default so the details are never missing. Fields left
	// blank in the admin settings are omitted rather than shown empty.
	let businessInfo = $derived.by(() => {
		const b = data.business_settings;
		if (!b) return [];
		const localized = (value, valueEn) =>
			(currentLanguage === 'en' && valueEn) ? valueEn : value;
		return [
			[m.footer_businessName(), localized(b.business_name, b.business_name_en)],
			[m.footer_representative(), localized(b.representative, b.representative_en)],
			[m.footer_businessRegistrationNumber(), b.business_registration_number],
			[m.footer_businessAddress(), localized(b.address, b.address_en)],
			[m.footer_businessPhone(), b.phone],
			// Third element: an href, so the email is a link rather than text.
			[m.footer_businessEmail(), b.email, b.email ? `mailto:${b.email}` : ''],
		].filter(([, value]) => value);
	});
</script>

<svelte:head>
	<title>{eventPreview ? `${eventPreview.name} | ${siteName}` : siteName}</title>
	{#if eventDescription}
		<meta name="description" content={eventDescription} />
		<meta property="og:description" content={eventDescription} />
		<meta property="twitter:description" content={eventDescription} />
	{:else if data.site_settings?.site_description}
		<meta name="description" content={data.site_settings.site_description} />
		<meta property="og:description" content={data.site_settings.site_description} />
		<meta property="twitter:description" content={data.site_settings.site_description} />
	{/if}
	{#if data.site_settings?.site_keywords}
		<meta name="keywords" content={data.site_settings.site_keywords} />
	{/if}
	<meta property="og:type" content="website" />
	<meta property="og:title" content={eventPreview ? `${eventPreview.name} | ${siteName}` : siteName} />
	<meta property="og:site_name" content={data.site_settings?.site_name ?? 'IEUM'} />
	<meta property="twitter:card" content="summary_large_image" />
	<meta property="twitter:title" content={eventPreview ? `${eventPreview.name} | ${siteName}` : siteName} />
	<meta property="og:image" content="{$page.url.origin}/og-image?url={encodeURIComponent($page.url.href)}" />
	<meta property="og:image:width" content="1200" />
	<meta property="og:image:height" content="630" />
	<meta property="twitter:image" content="{$page.url.origin}/og-image?url={encodeURIComponent($page.url.href)}" />
	<!-- Pages build their content in the browser, so a reader that does not run
	     scripts sees nothing. Point it at the plain-text equivalent - the one for
	     this event where the path names one. This sits in the layout head
	     deliberately: the page components below never render server-side. -->
	{#if eventTextUrl}
		<link rel="alternate" type="text/plain" href={eventTextUrl} title="Plain-text details for this event" />
	{/if}
</svelte:head>

{#if isLoading}
	<!-- The event as text, rendered server-side as a real element - not
	     <noscript>, which extraction tools strip along with <script>, leaving
	     them nothing. It sits in normal flow beneath the opaque, full-screen
	     spinner overlay, so a person never reads it, and the whole block is
	     removed the moment the app hydrates. A tool that fetches this URL and
	     keeps body text gets the full event from one request. -->
	{#if data.event_text}
		<pre class="whitespace-pre-wrap break-words p-6 text-sm text-gray-700">{data.event_text}</pre>
	{/if}
	<div class="fixed inset-0 bg-white flex items-center justify-center z-50">
		<Spinner size="12" />
	</div>
{:else}
	{#key currentLanguage}
	<div class={isReceiptPage ? '' : 'flex min-h-screen flex-col bg-white'}>
{#if !isReceiptPage}
<header class="relative z-30 border-b border-[#D9DEE5] bg-white">
	<div class="container mx-auto flex h-16 items-center justify-between gap-4 px-4 sm:px-7">
		<!-- Logo -->
		<a href="/" class="flex shrink-0 items-center">
			<img src="/logo.webp" class="h-9 sm:h-10" alt="Logo" />
		</a>

		<div class="flex items-center gap-1 sm:gap-2">
			<!-- Primary navigation -->
			<nav class="mr-2 hidden items-center gap-1 md:flex">
				{#each navLinks as link}
					{@const active = link.match($page.url.pathname)}
					<a
						href={link.href}
						aria-current={active ? 'page' : undefined}
						class="relative px-3 py-5 text-[0.9375rem] transition-colors {active ? 'font-bold text-[#13213A]' : 'text-[#5B6676] hover:text-[#13213A]'}"
					>
						{link.label()}
						{#if active}<span class="absolute inset-x-3 -bottom-px h-0.5 bg-primary-700"></span>{/if}
					</a>
				{/each}
			</nav>

			<!-- Language Selector -->
			<button type="button" class="flex items-center gap-1 rounded-md px-2.5 py-2 text-sm font-bold text-[#13213A] transition-colors hover:bg-[#F2F4F7]">
				<Globe class="h-[1.125rem] w-[1.125rem]" />
				<span>{currentLanguage.toUpperCase()}</span>
				<ChevronDown class="h-3.5 w-3.5 text-[#8B95A3]" />
			</button>
			<Dropdown simple bind:open={languageDropdownOpen}>
				{#each languages as lang}
					<DropdownItem onclick={() => { switchLanguage(lang.code); languageDropdownOpen = false; }}>
						{lang.name}
					</DropdownItem>
				{/each}
			</Dropdown>

			{#if data.user}
				<!-- User Profile Dropdown -->
				<button type="button" class="ml-1 flex h-9 w-9 items-center justify-center rounded-full bg-[#13213A] text-sm font-bold text-white transition-colors hover:bg-primary-700" aria-label={m.nav_myProfile()}>
					{data.user.first_name.charAt(0)}{data.user.last_name.charAt(0)}
				</button>
				<Dropdown simple placement="bottom-end" bind:open={profileDropdownOpen}>
					<DropdownHeader>
						<span class="block text-sm font-semibold">{data.user.first_name} {data.user.last_name}</span>
						<span class="block truncate text-sm text-gray-500">{data.user.email}</span>
					</DropdownHeader>
					<DropdownItem href="/profile" onclick={() => profileDropdownOpen = false}>{m.nav_myProfile()}</DropdownItem>
					<DropdownDivider />
					<DropdownItem href="/registration-history" onclick={() => profileDropdownOpen = false}>{m.nav_registrationHistory()}</DropdownItem>
					<DropdownItem href="/payment-history" onclick={() => profileDropdownOpen = false}>{m.nav_paymentHistory()}</DropdownItem>
					{#if data.user.is_staff}
						<DropdownDivider />
						<DropdownItem href="/{data.admin_page_name}" onclick={() => profileDropdownOpen = false}>{m.nav_adminPage()}</DropdownItem>
					{/if}
					<DropdownDivider />
					<DropdownItem href="/logout" data-sveltekit-reload onclick={() => profileDropdownOpen = false}>{m.nav_signOut()}</DropdownItem>
				</Dropdown>
			{:else}
				<!-- Login Button -->
				<a
					href="/login?next={encodeURIComponent(nextPath)}"
					class="ml-1 inline-flex h-9 items-center rounded-md bg-[#13213A] px-4 text-sm font-bold text-white transition-colors hover:bg-primary-700 sm:px-5"
				>
					{m.nav_login()}
				</a>
			{/if}
		</div>
	</div>
</header>
{/if}

{@render children()}

<CookieConsent />

<div class="flex-1"></div>

{#if !isReceiptPage}
<footer class="mt-16 border-t border-[#D9DEE5] bg-white">
	<div class="container mx-auto px-4 py-8 sm:px-7">
		<div class="flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
			<div class="flex flex-wrap items-center gap-x-6 gap-y-3">
				<a href="/" class="inline-block shrink-0">
					<img src="/logo.webp" class="h-8 w-auto opacity-90 transition-opacity hover:opacity-100" alt="Logo" />
				</a>
				<nav aria-label={m.footer_legal()} class="flex flex-wrap items-center text-sm text-[#13213A]">
					{#each footerLinks as link, i}
						{#if i > 0}<span class="mx-3 h-3.5 w-px bg-gray-300" aria-hidden="true"></span>{/if}
						<a href={link.href} class="transition-colors hover:text-primary-700">{link.label()}</a>
					{/each}
				</nav>
			</div>
			<p class="text-xs text-gray-500">
				© {new Date().getFullYear()} {siteName}. {m.footer_copyright()}
				<span class="mx-1.5 text-gray-300">·</span>
				{m.footer_poweredBy()}
				<a
					href="https://github.com/pjb7687/ieum"
					target="_blank"
					rel="noopener noreferrer"
					class="underline-offset-4 transition-colors hover:text-gray-800 hover:underline"
				>IEUM</a>
			</p>
		</div>

		<!-- Business registration details (published as text for card issuer review) -->
		{#if businessInfo.length > 0}
			<address class="mt-6 border-t border-gray-100 pt-5 not-italic">
				<h2 class="sr-only">{m.footer_businessInfo()}</h2>
				<dl class="flex flex-wrap gap-x-5 gap-y-1.5 text-xs leading-relaxed">
					{#each businessInfo as [label, value, href]}
						<div class="flex gap-1.5">
							<dt class="text-gray-400">{label}</dt>
							<dd class="text-gray-600">
								{#if href}<a href={href} class="hover:underline">{value}</a>{:else}{value}{/if}
							</dd>
						</div>
					{/each}
				</dl>
			</address>
		{/if}
	</div>
</footer>
{/if}
	</div>
	{/key}
{/if}
