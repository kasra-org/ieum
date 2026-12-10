<script>
    let { data } = $props();
    import { A, Alert } from '$lib/components/ui';
    import { Mail } from '@lucide/svelte';
    import * as m from '$lib/paraglide/messages.js';
</script>

<svelte:head>
    <title>{m.verifyEmailPending_title()} | {data.site_settings?.site_name ?? 'IEUM'}</title>
</svelte:head>

<!-- Page Header Card -->
<div class="page-hero mb-8 border-b-2 border-[#13213A] pb-6">
    <div class="relative">
        <h1 class="text-[1.75rem] font-bold leading-tight tracking-[-0.02em] text-[#13213A] sm:text-[2.25rem]">{m.verifyEmailPending_title()}</h1>
        <p class="mt-3 text-[0.9375rem] text-[#5B6676]">{m.verifyEmailPending_description()}</p>
    </div>
</div>

<!-- Content Card -->
<div class="bg-white border border-gray-200 rounded-lg p-8">
    <div class="flex items-start gap-4">
        <div class="flex-shrink-0">
            <Mail class="w-12 h-12 text-blue-600" />
        </div>
        <div class="flex-1">
            <h2 class="text-xl font-semibold text-gray-900 mb-3">{m.verifyEmailPending_checkInbox()}</h2>
            <p class="text-gray-700 mb-4">{m.verifyEmailPending_instructions()}</p>
            <Alert color="blue" class="mb-0">
                {m.verifyEmailPending_spamWarning()}
            </Alert>
        </div>
    </div>
</div>