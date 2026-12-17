/* ============================================================
   COMPASS — 3D login background (three.js)

   A holographic compass: faceted 8-point rose, graduated dial with
   N/E/S/W, a spring-loaded needle that swings toward the pointer,
   gimbal rings, a drifting knowledge-graph web and a starfield.

   It renders only while #onboardingOverlay is visible (a
   MutationObserver watches its class list), so every way the login
   screen is shown or hidden (sign-in, logout, session restore) is
   covered without the app code calling in. No WebGL: the CSS
   gradient behind the canvas stays. prefers-reduced-motion: one
   static frame.
   ============================================================ */
import * as THREE from 'three';

const canvas = document.getElementById('compassBg');
const overlay = document.getElementById('onboardingOverlay');

const PALETTE = {
    sky: 0x38bdf8,
    blue: 0x3b82f6,
    deep: 0x1e3a8a,
    cyan: 0x22d3ee,
    ice: 0xbfdbfe,
    red: 0xf87171,
    silver: 0xe2e8f0,
};

function webglAvailable() {
    try {
        const c = document.createElement('canvas');
        return !!(window.WebGLRenderingContext && (c.getContext('webgl2') || c.getContext('webgl')));
    } catch (_) {
        return false;
    }
}

// Radial glow texture shared by halos and graph nodes
function makeGlowTexture(inner = 'rgba(255,255,255,1)', mid = 'rgba(56,189,248,0.35)') {
    const size = 128;
    const c = document.createElement('canvas');
    c.width = c.height = size;
    const g = c.getContext('2d');
    const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, inner);
    grad.addColorStop(0.25, mid);
    grad.addColorStop(1, 'rgba(0,0,0,0)');
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    const tex = new THREE.CanvasTexture(c);
    tex.colorSpace = THREE.SRGBColorSpace;
    return tex;
}

function makeLabel(text, color) {
    const c = document.createElement('canvas');
    c.width = c.height = 128;
    const tex = new THREE.CanvasTexture(c);
    tex.colorSpace = THREE.SRGBColorSpace;
    const draw = () => {
        const g = c.getContext('2d');
        g.clearRect(0, 0, 128, 128);
        g.font = '700 84px Outfit, Inter, sans-serif';
        g.textAlign = 'center';
        g.textBaseline = 'middle';
        g.shadowColor = color;
        g.shadowBlur = 18;
        g.fillStyle = color;
        g.fillText(text, 64, 68);
        tex.needsUpdate = true;
    };
    draw();
    // Redraw once the web font has loaded
    document.fonts?.ready?.then(draw).catch(() => {});
    const sprite = new THREE.Sprite(new THREE.SpriteMaterial({
        map: tex, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
    }));
    return sprite;
}

// Faceted 8-point compass rose: each point is two triangles rising to a centre apex,
// one lit and one shaded half, the classic engraved-rose look.
function buildRose() {
    const positions = [];
    const groupLight = [];
    const groupDark = [];
    const apex = new THREE.Vector3(0, 0, 0.32);
    const innerR = 0.42;
    for (let i = 0; i < 8; i++) {
        const a = Math.PI / 2 - i * Math.PI / 4;       // start at North, go clockwise
        const cardinal = i % 2 === 0;
        const r = cardinal ? 3.05 : 1.95;
        const z = cardinal ? 0.0 : 0.06;                // intercardinals sit slightly forward
        const tip = new THREE.Vector3(Math.cos(a) * r, Math.sin(a) * r, z);
        const half = Math.PI / 8;
        const left = new THREE.Vector3(Math.cos(a + half) * innerR, Math.sin(a + half) * innerR, z);
        const right = new THREE.Vector3(Math.cos(a - half) * innerR, Math.sin(a - half) * innerR, z);
        const start = positions.length / 3;
        positions.push(apex.x, apex.y, apex.z, left.x, left.y, left.z, tip.x, tip.y, tip.z);
        groupLight.push(start);
        positions.push(apex.x, apex.y, apex.z, tip.x, tip.y, tip.z, right.x, right.y, right.z);
        groupDark.push(start + 3);
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
    geo.computeVertexNormals();
    // Material index 0 for the lit halves, 1 for the shaded halves
    groupLight.forEach((s) => geo.addGroup(s, 3, 0));
    groupDark.forEach((s) => geo.addGroup(s, 3, 1));

    const light = new THREE.MeshStandardMaterial({
        color: 0x93c5fd, emissive: PALETTE.blue, emissiveIntensity: 0.35,
        metalness: 0.65, roughness: 0.28, flatShading: true, side: THREE.DoubleSide,
    });
    const dark = new THREE.MeshStandardMaterial({
        color: 0x1d4ed8, emissive: PALETTE.deep, emissiveIntensity: 0.5,
        metalness: 0.7, roughness: 0.35, flatShading: true, side: THREE.DoubleSide,
    });
    const mesh = new THREE.Mesh(geo, [light, dark]);

    // Glowing outline of the rose
    const edges = new THREE.LineSegments(
        new THREE.EdgesGeometry(geo, 1),
        new THREE.LineBasicMaterial({ color: PALETTE.sky, transparent: true, opacity: 0.55, blending: THREE.AdditiveBlending }),
    );
    const g = new THREE.Group();
    g.add(mesh, edges);
    g.userData.materials = [light, dark];
    return g;
}

// Graduated dial: 120 ticks, longer every 5th and 30th
function buildDial() {
    const g = new THREE.Group();
    const pts = [];
    for (let i = 0; i < 120; i++) {
        const a = (i / 120) * Math.PI * 2;
        const long = i % 10 === 0;
        const mid = i % 5 === 0;
        const r0 = 3.55;
        const r1 = long ? 3.98 : mid ? 3.85 : 3.75;
        pts.push(Math.cos(a) * r0, Math.sin(a) * r0, 0, Math.cos(a) * r1, Math.sin(a) * r1, 0);
    }
    const tickGeo = new THREE.BufferGeometry();
    tickGeo.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
    g.add(new THREE.LineSegments(tickGeo, new THREE.LineBasicMaterial({
        color: PALETTE.sky, transparent: true, opacity: 0.75, blending: THREE.AdditiveBlending,
    })));

    const ringMat = new THREE.MeshStandardMaterial({
        color: 0x60a5fa, emissive: PALETTE.blue, emissiveIntensity: 0.8, metalness: 0.8, roughness: 0.25,
    });
    g.add(new THREE.Mesh(new THREE.TorusGeometry(4.25, 0.07, 16, 220), ringMat));        // bezel
    g.add(new THREE.Mesh(new THREE.TorusGeometry(3.45, 0.025, 8, 200), ringMat));        // inner rim

    // Cardinal letters, just inside the bezel at 4.75
    const labels = [['N', Math.PI / 2, '#fca5a5'], ['E', 0, '#bae6fd'], ['S', -Math.PI / 2, '#bae6fd'], ['W', Math.PI, '#bae6fd']];
    labels.forEach(([t, a, col]) => {
        const s = makeLabel(t, col);
        s.position.set(Math.cos(a) * 4.8, Math.sin(a) * 4.8, 0.05);
        s.scale.setScalar(0.85);
        g.add(s);
    });
    return g;
}

// Needle: red north half and silver south half, each a faceted diamond
function buildNeedle() {
    const g = new THREE.Group();
    const half = (len, color, emissive) => {
        const w = 0.26;
        const h = 0.22;
        const v = [
            0, len, 0.12,   -w, 0, 0.12,   0, 0, 0.12 + h,
            0, len, 0.12,    0, 0, 0.12 + h,  w, 0, 0.12,
        ];
        const geo = new THREE.BufferGeometry();
        geo.setAttribute('position', new THREE.Float32BufferAttribute(v, 3));
        geo.computeVertexNormals();
        return new THREE.Mesh(geo, new THREE.MeshStandardMaterial({
            color, emissive, emissiveIntensity: 0.55, metalness: 0.5, roughness: 0.3,
            flatShading: true, side: THREE.DoubleSide,
        }));
    };
    g.add(half(3.2, PALETTE.red, 0xb91c1c));
    g.add(half(-3.2, PALETTE.silver, 0x64748b));
    const cap = new THREE.Mesh(
        new THREE.CylinderGeometry(0.28, 0.32, 0.18, 32),
        new THREE.MeshStandardMaterial({ color: 0xdbeafe, emissive: PALETTE.sky, emissiveIntensity: 0.6, metalness: 0.9, roughness: 0.2 }),
    );
    cap.rotation.x = Math.PI / 2;
    cap.position.z = 0.42;
    g.add(cap);
    g.position.z = 0.3;   // ride above the rose's centre apex
    return g;
}

function buildGimbals() {
    const g = new THREE.Group();
    const mk = (r, opacity, color) => new THREE.Mesh(
        new THREE.TorusGeometry(r, 0.018, 8, 260),
        new THREE.MeshBasicMaterial({ color, transparent: true, opacity, blending: THREE.AdditiveBlending, depthWrite: false }),
    );
    const a = mk(5.4, 0.45, PALETTE.sky);
    const b = mk(5.9, 0.3, PALETTE.cyan);
    const c = mk(6.5, 0.18, PALETTE.blue);
    a.rotation.x = Math.PI / 2.4;
    b.rotation.y = Math.PI / 2.2;
    c.rotation.x = Math.PI / 3;
    c.rotation.y = Math.PI / 5;
    g.add(a, b, c);
    g.userData.rings = [a, b, c];
    return g;
}

// Knowledge-graph web: nodes on a shell, each linked to its nearest neighbours
function buildGraph(glowTex, count) {
    const g = new THREE.Group();
    const nodes = [];
    const rand = mulberry32(42);
    for (let i = 0; i < count; i++) {
        // Even-ish spread on a sphere (Fibonacci), jittered in radius
        const y = 1 - (i / (count - 1)) * 2;
        const rad = Math.sqrt(1 - y * y);
        const th = i * Math.PI * (3 - Math.sqrt(5));
        const R = 7.2 + rand() * 2.2;
        nodes.push(new THREE.Vector3(Math.cos(th) * rad * R, y * R * 0.75, Math.sin(th) * rad * R));
    }
    const nodePos = new Float32Array(nodes.length * 3);
    nodes.forEach((p, i) => nodePos.set([p.x, p.y, p.z], i * 3));
    const nodeGeo = new THREE.BufferGeometry();
    nodeGeo.setAttribute('position', new THREE.BufferAttribute(nodePos, 3));
    const nodeMat = new THREE.PointsMaterial({
        size: 0.55, map: glowTex, color: 0x7dd3fc, transparent: true, depthWrite: false,
        blending: THREE.AdditiveBlending, sizeAttenuation: true,
    });
    g.add(new THREE.Points(nodeGeo, nodeMat));

    const edgePts = [];
    const seen = new Set();
    nodes.forEach((p, i) => {
        const near = nodes
            .map((q, j) => [j, p.distanceToSquared(q)])
            .filter(([j]) => j !== i)
            .sort((x, y) => x[1] - y[1])
            .slice(0, 3);
        near.forEach(([j]) => {
            const key = i < j ? `${i}-${j}` : `${j}-${i}`;
            if (seen.has(key)) return;
            seen.add(key);
            edgePts.push(p.x, p.y, p.z, nodes[j].x, nodes[j].y, nodes[j].z);
        });
    });
    const edgeGeo = new THREE.BufferGeometry();
    edgeGeo.setAttribute('position', new THREE.Float32BufferAttribute(edgePts, 3));
    const edgeMat = new THREE.LineBasicMaterial({
        color: PALETTE.blue, transparent: true, opacity: 0.22, blending: THREE.AdditiveBlending, depthWrite: false,
    });
    g.add(new THREE.LineSegments(edgeGeo, edgeMat));
    g.userData.nodeMat = nodeMat;
    g.userData.edgeMat = edgeMat;
    return g;
}

function buildStars(count) {
    const rand = mulberry32(7);
    const pos = new Float32Array(count * 3);
    const col = new Float32Array(count * 3);
    const c = new THREE.Color();
    for (let i = 0; i < count; i++) {
        const u = rand() * 2 - 1;
        const th = rand() * Math.PI * 2;
        const r = 35 + rand() * 60;
        const s = Math.sqrt(1 - u * u);
        pos.set([Math.cos(th) * s * r, u * r, Math.sin(th) * s * r - 20], i * 3);
        c.setHSL(0.55 + rand() * 0.1, 0.6, 0.65 + rand() * 0.3);
        col.set([c.r, c.g, c.b], i * 3);
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    geo.setAttribute('color', new THREE.BufferAttribute(col, 3));
    return new THREE.Points(geo, new THREE.PointsMaterial({
        size: 0.22, vertexColors: true, transparent: true, opacity: 0.85, depthWrite: false, sizeAttenuation: true,
    }));
}

// Small seeded PRNG so the scene looks the same on every load
function mulberry32(a) {
    return function () {
        a |= 0; a = (a + 0x6D2B79F5) | 0;
        let t = Math.imul(a ^ (a >>> 15), 1 | a);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
}

function wrapAngle(a) {
    return Math.atan2(Math.sin(a), Math.cos(a));
}

function init() {
    if (!canvas || !overlay || !webglAvailable()) return null;

    let renderer;
    try {
        renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'high-performance' });
    } catch (_) {
        return null;   // keep the CSS gradient
    }
    renderer.setClearColor(0x000000, 0);
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.15;

    const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const lowPower = (navigator.hardwareConcurrency || 8) <= 4;

    const scene = new THREE.Scene();
    scene.fog = new THREE.FogExp2(0x070d1a, 0.012);
    const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 200);
    camera.position.set(0, 0, 15);

    scene.add(new THREE.HemisphereLight(0x93c5fd, 0x0b1424, 1.1));
    const key = new THREE.DirectionalLight(0xe0f2fe, 2.4);
    key.position.set(-6, 8, 10);
    scene.add(key);
    const rim = new THREE.DirectionalLight(0x22d3ee, 1.6);
    rim.position.set(8, -4, 4);
    scene.add(rim);

    const glowTex = makeGlowTexture();

    // Compass assembly, tilted a little toward the viewer
    const compass = new THREE.Group();
    const rose = buildRose();
    const dial = buildDial();
    const needle = buildNeedle();
    const gimbals = buildGimbals();
    compass.add(rose, dial, needle, gimbals);

    const halo = new THREE.Sprite(new THREE.SpriteMaterial({
        map: makeGlowTexture('rgba(56,189,248,0.55)', 'rgba(37,99,235,0.18)'),
        transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
    }));
    halo.scale.setScalar(16);
    halo.position.z = -1;
    compass.add(halo);

    const baseTilt = new THREE.Euler(-0.42, 0.18, 0);
    compass.rotation.copy(baseTilt);
    scene.add(compass);

    const graph = buildGraph(glowTex, lowPower ? 28 : 44);
    scene.add(graph);
    const stars = buildStars(lowPower ? 700 : 1600);
    scene.add(stars);

    // ---- pointer -> needle target + parallax ----
    const pointer = { x: 0, y: 0, active: false, last: 0 };
    const onMove = (e) => {
        const p = e.touches ? e.touches[0] : e;
        pointer.x = (p.clientX / window.innerWidth) * 2 - 1;
        pointer.y = -((p.clientY / window.innerHeight) * 2 - 1);
        pointer.active = true;
        pointer.last = performance.now();
    };
    window.addEventListener('pointermove', onMove, { passive: true });
    window.addEventListener('touchmove', onMove, { passive: true });

    // Where the compass sits, in NDC x (for aiming the needle at the pointer)
    let compassNdcX = 0;

    function resize() {
        const w = window.innerWidth;
        const h = window.innerHeight;
        renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
        renderer.setSize(w, h, false);
        camera.aspect = w / h;
        // Pull back on portrait screens so the bezel still fits
        camera.position.z = camera.aspect < 1 ? 15 / Math.max(camera.aspect, 0.55) : 15;
        camera.updateProjectionMatrix();

        // Wide screens: the login card moves left (CSS .login-wide) and the compass fills the
        // free space on the right, fully visible. Otherwise it stays centred behind the card.
        // Split layout whenever the compass has room beside the card (>= 480 px free)
        const panelRight = Math.max(0.06 * w, w / 2 - 640) + 440;    // #loginPanel max-width; margin matches styles.css
        const wide = w >= 1024 && w - panelRight >= 480;
        document.body.classList.toggle('login-wide', wide);
        const halfH = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) * camera.position.z;
        const halfW = halfH * camera.aspect;
        let x = 0;
        let scale = 1;
        if (wide) {
            const centrePx = (panelRight + w) / 2;
            x = (centrePx / w * 2 - 1) * halfW;
            const freeWorld = ((w - panelRight) / w) * 2 * halfW;
            scale = Math.min(1.05, freeWorld / 11.5, (2 * halfH) / 11.5);  // N/S labels at r≈4.8, plus margin
        }
        compass.position.x = x;
        compass.scale.setScalar(scale);
        graph.position.x = x * 0.85;
        compassNdcX = x / halfW;
    }
    resize();
    window.addEventListener('resize', () => { resize(); if (reducedMotion) renderer.render(scene, camera); });

    // Needle spring state
    let needleAngle = 0.6;
    let needleVel = 0;
    const clock = new THREE.Clock();
    let raf = 0;

    function step() {
        const dt = Math.min(clock.getDelta(), 0.05);
        const t = clock.elapsedTime;

        // Target: the pointer's bearing from screen centre; after 4 s idle, settle back to
        // North with a gentle searching sway.
        const idle = !pointer.active || performance.now() - pointer.last > 4000;
        const target = idle
            ? Math.sin(t * 0.45) * 0.35 + Math.sin(t * 1.3) * 0.08
            : Math.atan2(pointer.y, (pointer.x - compassNdcX) * camera.aspect) - Math.PI / 2;
        const diff = wrapAngle(target - needleAngle);
        needleVel += diff * 9.0 * dt;          // spring
        needleVel *= Math.pow(0.08, dt);        // damping → a couple of overshoots, then rest
        needleAngle += needleVel * dt * 4;
        needle.rotation.z = needleAngle;

        // Parallax tilt toward the pointer
        const px = idle ? Math.sin(t * 0.2) * 0.15 : pointer.x;
        const py = idle ? Math.cos(t * 0.17) * 0.1 : pointer.y;
        compass.rotation.x += (baseTilt.x - py * 0.22 - compass.rotation.x) * 0.04;
        compass.rotation.y += (baseTilt.y + px * 0.3 - compass.rotation.y) * 0.04;

        // Rose breathes; dial turns very slowly; gimbals precess
        const breathe = 0.5 + 0.5 * Math.sin(t * 1.4);
        rose.userData.materials[0].emissiveIntensity = 0.25 + breathe * 0.3;
        dial.rotation.z = Math.sin(t * 0.07) * 0.05;
        const [g1, g2, g3] = gimbals.userData.rings;
        g1.rotation.z += dt * 0.25;
        g2.rotation.x += dt * 0.18;
        g3.rotation.y -= dt * 0.12;
        halo.material.opacity = 0.75 + breathe * 0.25;

        graph.rotation.y += dt * 0.05;
        graph.rotation.x = Math.sin(t * 0.1) * 0.12;
        graph.userData.nodeMat.size = 0.5 + Math.sin(t * 2.0) * 0.08;
        graph.userData.edgeMat.opacity = 0.16 + breathe * 0.1;
        stars.rotation.y += dt * 0.008;

        renderer.render(scene, camera);
    }

    function loop() {
        step();
        raf = requestAnimationFrame(loop);
    }

    function shouldRun() {
        return !overlay.classList.contains('hidden') && !document.hidden;
    }

    function start() {
        if (raf || !shouldRun()) return;
        if (reducedMotion) {
            step();
            return;
        }
        clock.getDelta();      // drop the time spent paused
        raf = requestAnimationFrame(loop);
    }

    function stop() {
        if (raf) cancelAnimationFrame(raf);
        raf = 0;
    }

    function sync() {
        if (shouldRun()) start(); else stop();
    }

    new MutationObserver(sync).observe(overlay, { attributes: true, attributeFilter: ['class'] });
    document.addEventListener('visibilitychange', sync);
    window.addEventListener('pagehide', () => { stop(); renderer.dispose(); });

    step();                         // first frame now, then fade the canvas in
    canvas.classList.add('ready');
    sync();

    return { start, stop, renderer };
}

window.CompassBg = init();
