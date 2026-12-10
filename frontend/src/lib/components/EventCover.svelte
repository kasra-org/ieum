<script>
    // An event's cover picture. Events have no images yet, so this draws a
    // placeholder: a small scatter plot of point clusters - the shape of a
    // single-cell embedding - seeded by the event's id, so every event gets
    // its own and keeps it, coloured by category. Flat on purpose: no
    // gradients or shadows. When events get images, render the image here and
    // every card follows.
    let { event, variant = 'thumb', class: className = '' } = $props();

    const PALETTES = {
        symposium: ['#1A5AD7', '#5B8DEF', '#A9C3F6', '#24365F'],
        conference: ['#4B4FC9', '#8285E3', '#BDBFF2', '#2C2E6B'],
        hackathon: ['#0F8A7A', '#43B6A4', '#9FD9CF', '#1E4B45'],
        workshop: ['#B8650A', '#E09A3E', '#F1CB92', '#5E3B0E'],
        meeting: ['#4A5668', '#7F8A9B', '#B9C0CB', '#2A3240'],
    };

    // mulberry32: small, fast and the same everywhere, so a cover never
    // changes between the server, the browser or a reload.
    function rng(seed) {
        let a = seed >>> 0;
        return () => {
            a = (a + 0x6d2b79f5) >>> 0;
            let t = a;
            t = Math.imul(t ^ (t >>> 15), t | 1);
            t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
            return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
        };
    }

    // Square for the large cover, 4:3 for list thumbnails - each drawn at the
    // shape it is shown in, so 'slice' crops little and dots keep their size.
    const W = $derived(variant === 'feature' ? 100 : 120);
    const H = $derived(variant === 'feature' ? 100 : 90);
    const R = $derived(variant === 'feature' ? 0.62 : 1.5);

    const points = $derived.by(() => {
        const rand = rng((event?.id ?? 1) * 2654435761);
        const gauss = () => {
            const u = 1 - rand(), v = rand();
            return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
        };
        const palette = PALETTES[event?.category] ?? PALETTES.conference;
        const clusters = 4 + Math.floor(rand() * 3);
        const perCluster = variant === 'feature' ? 70 : 22;
        const out = [];
        for (let c = 0; c < clusters; c++) {
            const cx = W * (0.18 + rand() * 0.64), cy = H * (0.18 + rand() * 0.64);
            const sx = W * (0.03 + rand() * 0.06), sy = H * (0.03 + rand() * 0.06);
            const tilt = rand() * Math.PI;
            const color = palette[c % palette.length];
            const n = Math.round(perCluster * (0.6 + rand() * 0.8));
            for (let i = 0; i < n; i++) {
                const gx = gauss() * sx, gy = gauss() * sy;
                const x = cx + gx * Math.cos(tilt) - gy * Math.sin(tilt);
                const y = cy + gx * Math.sin(tilt) + gy * Math.cos(tilt);
                if (x > 4 && x < W - 4 && y > 4 && y < H - 4) out.push([x, y, color]);
            }
        }
        return out;
    });
</script>

<div class="relative overflow-hidden bg-[#F2F4F7] {className}" aria-hidden="true">
    <svg class="absolute inset-0 h-full w-full" viewBox="0 0 {W} {H}" preserveAspectRatio="xMidYMid slice">
        <!-- plot axes -->
        <path d="M8 6V{H - 8}H{W - 6}" fill="none" stroke="#C9D0DA" stroke-width="0.5" vector-effect="non-scaling-stroke" />
        {#each points as [x, y, color]}
            <circle cx={x.toFixed(1)} cy={y.toFixed(1)} r={R} fill={color} fill-opacity="0.85" />
        {/each}
    </svg>
</div>
