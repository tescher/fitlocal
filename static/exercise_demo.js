// Exercise form demos (templates/_exercise_demo.html, demos.py).
// The server stores only which demo goes with an exercise; pictures and videos
// load here, straight from wger.de's API, or from the user's own link.
(function () {
    'use strict';

    const WGER = 'https://wger.de';
    const LICENSES = {
        1: ['CC BY-SA 3.0', 'https://creativecommons.org/licenses/by-sa/3.0/'],
        2: ['CC BY-SA 4.0', 'https://creativecommons.org/licenses/by-sa/4.0/'],
        3: ['CC0', 'https://creativecommons.org/publicdomain/zero/1.0/'],
        4: ['CC BY 4.0', 'https://creativecommons.org/licenses/by/4.0/'],
        5: ['ODbL', 'https://opendatacommons.org/licenses/odbl/'],
    };
    const CATALOG_KEY = 'fitlocal.wgerCatalog.v1';
    const CATALOG_MAX_AGE_MS = 7 * 24 * 3600 * 1000;
    const MAX_RESULTS = 30;

    const demos = window.EXERCISE_DEMOS || {};
    const infoCache = {};
    let catalog = null;          // [{i: id, n: name, t: thumb url, ni: images, nv: videos}]
    let catalogPromise = null;
    let current = null;          // exercise name the modal is open for
    let preview = null;          // search result being previewed

    const $ = function (id) { return document.getElementById(id); };

    function el(tag, attrs, text) {
        const node = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) {
            if (k === 'class') node.className = attrs[k];
            else node.setAttribute(k, attrs[k]);
        });
        if (text != null) node.textContent = text;
        return node;
    }

    // ---- Search: match exercise names despite different wording ----

    // Words that describe a variation rather than the movement count for less.
    const SOFT_WORDS = new Set(['light', 'heavy', 'slow', 'tempo', 'bodyweight', 'standing', 'seated',
        'supported', 'single', 'arm', 'alternating', 'dumbbell', 'barbell', 'cable', 'band', 'machine',
        'weighted', 'assisted', 'grip', 'wide', 'close', 'narrow', 'neutral', 'hold', 'each', 'side']);
    const STOP_WORDS = new Set(['with', 'or', 'and', 'the', 'a', 'an', 'on', 'to', 'of', 'in', 'for',
        'at', 'using', 'from', 'if', 'needed', 'variation', 'exercise']);

    function normalizeName(name) {
        let s = String(name || '').toLowerCase()
            .replace(/[’']/g, '')
            .replace(/\bdbs?\b/g, 'dumbbell')
            .replace(/\bez[- ]?bar\b|\bsz[- ]?bar\b/g, 'ez bar')
            .replace(/\bpull[- ]?downs?\b/g, 'pulldown')
            .replace(/\bpull[- ]?ups?\b/g, 'pullup')
            .replace(/\bchin[- ]?ups?\b/g, 'chinup')
            .replace(/\bpush[- ]?ups?\b|\bpress[- ]?ups?\b/g, 'pushup')
            .replace(/\bstep[- ]?ups?\b/g, 'stepup')
            .replace(/\bsit[- ]?ups?\b/g, 'situp')
            .replace(/\bskull[- ]?crushers?\b/g, 'skullcrusher')
            .replace(/\bbenchpress\b/g, 'bench press')
            .replace(/\brdl\b/g, 'romanian deadlift')
            .replace(/\bohp\b/g, 'overhead press')
            .replace(/\browing\b/g, 'row')
            .replace(/\bfl(?:ies|yes)\b/g, 'fly')
            .replace(/[^a-z0-9]+/g, ' ');
        return s.split(' ').filter(Boolean).map(function (w) {
            return (w.length > 3 && w.endsWith('s') && !w.endsWith('ss')) ? w.slice(0, -1) : w;
        }).filter(function (w) { return !STOP_WORDS.has(w); });
    }

    function scoreName(queryWords, candidateName) {
        const words = normalizeName(candidateName);
        const have = new Set(words);
        let total = 0, got = 0, core = 0;
        queryWords.forEach(function (w) {
            const weight = SOFT_WORDS.has(w) ? 0.35 : 1;
            total += weight;
            if (have.has(w)) { got += weight; if (weight === 1) core++; }
        });
        if (!core && !(total && got === total)) return 0;
        const extra = words.filter(function (w) { return queryWords.indexOf(w) < 0; }).length;
        return got / total - 0.04 * extra;
    }

    function searchCatalog(query, items) {
        const q = normalizeName(String(query || '').replace(/\([^)]*\)/g, ' '));
        if (!q.length) return [];
        return items.map(function (it) { return {it: it, s: scoreName(q, it.n)}; })
            .filter(function (r) { return r.s > 0; })
            .sort(function (a, b) { return (b.s - a.s) || (b.it.nv - a.it.nv) || (b.it.ni - a.it.ni); })
            .slice(0, MAX_RESULTS)
            .map(function (r) { return r.it; });
    }

    // ---- wger data ----

    async function getJSON(url) {
        const resp = await fetch(url, {credentials: 'omit'});
        if (!resp.ok) throw new Error('wger answered ' + resp.status);
        return resp.json();
    }

    async function getAll(url) {
        const out = [];
        let next = url;
        while (next) {
            const page = await getJSON(next);
            out.push.apply(out, page.results || []);
            next = page.next;
        }
        return out;
    }

    // Only exercises with a picture or video, cached on this device for a week.
    function loadCatalog() {
        if (catalog) return Promise.resolve(catalog);
        try {
            const saved = JSON.parse(localStorage.getItem(CATALOG_KEY) || 'null');
            if (saved && Date.now() - saved.at < CATALOG_MAX_AGE_MS && saved.items.length) {
                catalog = saved.items;
                return Promise.resolve(catalog);
            }
        } catch (e) { /* rebuild below */ }
        if (!catalogPromise) {
            catalogPromise = Promise.all([
                getAll(WGER + '/api/v2/exercise-translation/?language=2&limit=1000'),
                getAll(WGER + '/api/v2/exerciseimage/?limit=1000'),
                getAll(WGER + '/api/v2/video/?limit=1000'),
            ]).then(function (res) {
                const names = {}, media = {};
                res[0].forEach(function (t) { if (!names[t.exercise]) names[t.exercise] = t.name; });
                res[1].forEach(function (img) {
                    const m = media[img.exercise] = media[img.exercise] || {ni: 0, nv: 0, t: ''};
                    m.ni++;
                    const thumb = (img.thumbnails && img.thumbnails.small) || img.image;
                    if (!m.t || img.is_main) m.t = thumb;
                });
                res[2].forEach(function (v) {
                    const m = media[v.exercise] = media[v.exercise] || {ni: 0, nv: 0, t: ''};
                    m.nv++;
                });
                catalog = Object.keys(media).filter(function (id) { return names[id]; }).map(function (id) {
                    const m = media[id];
                    return {i: Number(id), n: names[id], t: m.t, ni: m.ni, nv: m.nv};
                });
                try { localStorage.setItem(CATALOG_KEY, JSON.stringify({at: Date.now(), items: catalog})); }
                catch (e) { /* storage full: keep it in memory */ }
                return catalog;
            }).catch(function (err) { catalogPromise = null; throw err; });
        }
        return catalogPromise;
    }

    function loadInfo(id) {
        if (!infoCache[id]) {
            infoCache[id] = getJSON(WGER + '/api/v2/exerciseinfo/' + id + '/').catch(function (err) {
                delete infoCache[id];
                throw err;
            });
        }
        return infoCache[id];
    }

    function englishName(info) {
        const t = (info.translations || []).find(function (x) { return x.language === 2; });
        return t ? t.name : '';
    }

    // Videos first (they show the whole movement), then pictures; main ones first.
    function mediaItems(info) {
        const byMain = function (a, b) { return (b.is_main ? 1 : 0) - (a.is_main ? 1 : 0); };
        const vids = (info.videos || []).slice().sort(byMain).map(function (v) {
            return {kind: 'video', src: v.video, author: v.license_author, license: v.license};
        });
        const imgs = (info.images || []).slice().sort(byMain).map(function (i) {
            return {kind: 'image', src: i.image, thumb: (i.thumbnails && i.thumbnails.small) || i.image,
                    author: i.license_author, license: i.license, poster: true};
        });
        return vids.concat(imgs);
    }

    // ---- Modal views ----

    function showPane(id) {
        ['demoView', 'demoPicker', 'demoLink'].forEach(function (p) { $(p).hidden = p !== id; });
        showError('');
    }

    function showError(msg) {
        $('demoError').hidden = !msg;
        $('demoError').textContent = msg || '';
    }

    function stopMedia() {
        $('demoStage').querySelectorAll('video').forEach(function (v) { v.pause(); });
    }

    function renderStage(item, posterSrc) {
        stopMedia();
        const stage = $('demoStage');
        stage.innerHTML = '';
        if (item.kind === 'youtube') {
            // YouTube's privacy-enhanced player (no cookies until play); the CSP allows only this frame host.
            const src = 'https://www.youtube-nocookie.com/embed/' + encodeURIComponent(item.youtubeId) +
                '?rel=0&playsinline=1' + (item.start ? '&start=' + item.start : '');
            const frame = el('iframe', {src: src, title: 'YouTube demo for ' + current, loading: 'lazy',
                allow: 'autoplay; encrypted-media; picture-in-picture; fullscreen',
                referrerpolicy: 'strict-origin-when-cross-origin', allowfullscreen: '',
                class: item.short ? 'demo-youtube demo-youtube-short' : 'demo-youtube'});
            stage.appendChild(frame);
        } else if (item.kind === 'video') {
            const v = el('video', {controls: '', playsinline: '', muted: '', loop: '', autoplay: '', preload: 'metadata'});
            v.muted = true;
            if (posterSrc) v.poster = posterSrc;
            v.src = item.src;
            v.addEventListener('error', function () { showError("This video didn't load."); });
            stage.appendChild(v);
        } else {
            const img = el('img', {alt: 'Demo for ' + current});
            img.src = item.src;
            img.addEventListener('error', function () { showError("This picture didn't load."); });
            stage.appendChild(img);
        }
    }

    function renderCredit(item, wgerId) {
        const credit = $('demoCredit');
        credit.innerHTML = '';
        if (!wgerId) {
            credit.appendChild(el('span', {}, 'From your link · '));
            credit.appendChild(el('a', {href: item.src, target: '_blank', rel: 'noopener noreferrer'},
                                   item.kind === 'youtube' ? 'Open on YouTube' : 'Open link'));
            return;
        }
        const lic = LICENSES[item.license];
        credit.appendChild(el('span', {}, (item.kind === 'video' ? 'Video' : 'Picture') + ': ' +
            (item.author || 'wger.de contributors') + ' · '));
        if (lic) {
            credit.appendChild(el('a', {href: lic[1], target: '_blank', rel: 'noopener noreferrer'}, lic[0]));
            credit.appendChild(el('span', {}, ' · '));
        }
        credit.appendChild(el('a', {href: WGER + '/en/exercise/' + wgerId + '/view/', target: '_blank',
                                    rel: 'noopener noreferrer'}, 'wger.de'));
    }

    function renderMedia(items, wgerId) {
        const thumbs = $('demoThumbs');
        thumbs.innerHTML = '';
        if (!items.length) {
            $('demoStage').innerHTML = '';
            $('demoCredit').innerHTML = '';
            showError('wger has no pictures or video for this exercise.');
            return;
        }
        const poster = (items.find(function (x) { return x.kind === 'image'; }) || {}).src;
        const show = function (idx) {
            renderStage(items[idx], poster);
            renderCredit(items[idx], wgerId);
            thumbs.querySelectorAll('button').forEach(function (b, i) { b.classList.toggle('active', i === idx); });
        };
        if (items.length > 1) {
            let vidNum = 0;
            items.forEach(function (item, idx) {
                const b = el('button', {type: 'button', class: 'demo-thumb',
                                        'aria-label': item.kind === 'video' ? 'Video ' + (++vidNum) : 'Picture ' + (idx + 1)});
                if (item.kind === 'video') b.appendChild(el('span', {class: 'demo-thumb-video'}, '▶'));
                else b.appendChild(el('img', {src: item.thumb, alt: '', loading: 'lazy'}));
                b.addEventListener('click', function () { show(idx); });
                thumbs.appendChild(b);
            });
        }
        show(0);
    }

    async function showWger(id, title, isPreview) {
        showPane('demoView');
        $('demoViewActions').hidden = !!isPreview;
        $('demoPreviewActions').hidden = !isPreview;
        $('exerciseDemoSubtitle').textContent = title ? 'wger: ' + title : '';
        $('demoStage').innerHTML = '<div class="demo-loading">Loading from wger.de…</div>';
        $('demoThumbs').innerHTML = '';
        $('demoCredit').innerHTML = '';
        try {
            const info = await loadInfo(id);
            if (!$('demoView').hidden && (isPreview ? preview && preview.i === id : true)) {
                $('exerciseDemoSubtitle').textContent = 'wger: ' + (englishName(info) || title || ('#' + id));
                renderMedia(mediaItems(info), id);
            }
        } catch (e) {
            $('demoStage').innerHTML = '';
            showError("Couldn't reach wger.de. Check the internet connection and try again.");
        }
    }

    function showLink(demo) {
        showPane('demoView');
        $('demoViewActions').hidden = false;
        $('demoPreviewActions').hidden = true;
        $('exerciseDemoSubtitle').textContent = '';
        $('demoThumbs').innerHTML = '';
        const item = demo.media === 'youtube'
            ? {kind: 'youtube', src: demo.url, youtubeId: demo.youtube_id, start: demo.start, short: demo.short}
            : {kind: demo.media === 'video' ? 'video' : 'image', src: demo.url};
        renderStage(item);
        renderCredit(item, null);
    }

    function showDemo(demo) {
        if (demo.source === 'url') showLink(demo);
        else showWger(demo.wger_id, demo.title, false);
    }

    function renderResults(items) {
        const box = $('demoResults');
        box.innerHTML = '';
        items.forEach(function (it) {
            const b = el('button', {type: 'button', class: 'demo-result'});
            const pic = el('span', {class: 'demo-result-pic'});
            if (it.t) pic.appendChild(el('img', {src: it.t, alt: '', loading: 'lazy'}));
            else pic.appendChild(el('span', {class: 'demo-result-play', 'aria-hidden': 'true'}, '▶'));
            if (it.nv) pic.appendChild(el('span', {class: 'demo-badge'}, '▶ Video'));
            b.appendChild(pic);
            b.appendChild(el('span', {class: 'demo-result-name'}, it.n));
            b.addEventListener('click', function () {
                preview = it;
                showWger(it.i, it.n, true);
            });
            box.appendChild(b);
        });
    }

    async function runDemoSearch() {
        const query = $('demoSearchInput').value;
        const status = $('demoStatus');
        if (!catalog) status.textContent = 'Loading wger exercises…';
        let items;
        try {
            items = await loadCatalog();
        } catch (e) {
            status.textContent = "Couldn't reach wger.de. You can still use your own link below.";
            renderResults([]);
            return;
        }
        if (query !== $('demoSearchInput').value) return;  // a newer search is running
        const found = searchCatalog(query, items);
        status.textContent = !query.trim() ? 'Type an exercise name.'
            : found.length ? found.length + (found.length === MAX_RESULTS ? '+' : '') + ' with pictures or video'
                : 'No matches. Try fewer or different words.';
        renderResults(found);
    }

    function openDemoPicker() {
        stopMedia();
        preview = null;
        showPane('demoPicker');
        $('exerciseDemoSubtitle').textContent = 'Choose a demo';
        const input = $('demoSearchInput');
        if (input.dataset.forName !== current) {
            input.value = current.replace(/\([^)]*\)/g, ' ').replace(/\s+/g, ' ').trim();
            input.dataset.forName = current;
        }
        runDemoSearch();
    }

    function showDemoResults() {
        stopMedia();
        showPane('demoPicker');
        $('exerciseDemoSubtitle').textContent = 'Choose a demo';
    }

    function showDemoLinkForm() {
        showPane('demoLink');
        $('exerciseDemoSubtitle').textContent = 'Your own link';
        const d = demos[current];
        $('demoLinkInput').value = d && d.source === 'url' ? d.url : '';
        $('demoLinkInput').focus();
    }

    async function saveExerciseDemo(choice) {
        showError('');
        const body = Object.assign({name: current}, choice);
        let resp, data;
        try {
            resp = await fetch('/api/exercise/demo', {
                method: 'POST',
                headers: {'Content-Type': 'application/json',
                          'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content},
                body: JSON.stringify(body),
            });
            data = await resp.json();
        } catch (e) {
            showError("Couldn't save. Check the connection to FitLocal and try again.");
            return;
        }
        if (!resp.ok) { showError(data.error || "Couldn't save."); return; }
        demos[current] = data;
        await refreshExerciseDemoButtons();
        if (data.state === 'set') showDemo(data);
        else closeExerciseDemo();
    }

    function useDemoPreview() {
        if (preview) saveExerciseDemo({source: 'wger', wger_id: preview.i, title: preview.n});
    }

    function saveDemoLink() {
        saveExerciseDemo({source: 'url', url: $('demoLinkInput').value.trim()});
    }

    function setButton(btn, demo) {
        const state = (demo && demo.state) || 'unset';
        btn.dataset.demoState = state;
        btn.textContent = state === 'set' ? 'Demo' : '+ Demo';
        btn.setAttribute('aria-label', (state === 'set' ? 'Show form demo for ' : 'Add a form demo for ') +
                         btn.dataset.exerciseName);
    }

    // Re-read demos for the names on the page (or just `names`): a choice also
    // applies to variations of the exercise (exercise_family()).
    async function refreshExerciseDemoButtons(names) {
        const buttons = Array.from(document.querySelectorAll('.btn-demo'))
            .filter(function (b) { return b.dataset.exerciseName; });
        const wanted = names || buttons.map(function (b) { return b.dataset.exerciseName; });
        await Promise.all(Array.from(new Set(wanted)).map(async function (name) {
            if (names && demos[name]) return;
            try {
                const r = await fetch('/api/exercise/demo?name=' + encodeURIComponent(name));
                if (r.ok) demos[name] = await r.json();
            } catch (e) { /* keep what the page had */ }
        }));
        buttons.forEach(function (b) { setButton(b, demos[b.dataset.exerciseName]); });
    }

    function onKey(e) { if (e.key === 'Escape') closeExerciseDemo(); }

    function openExerciseDemo(name) {
        if (!name) return;
        current = name;
        $('exerciseDemoTitle').textContent = name;
        $('exerciseDemoModal').style.display = 'flex';
        document.addEventListener('keydown', onKey);
        const demo = demos[name];
        if (demo && demo.state === 'set') showDemo(demo);
        else openDemoPicker();
    }

    function closeExerciseDemo() {
        stopMedia();
        $('exerciseDemoModal').style.display = 'none';
        $('demoStage').innerHTML = '';
        document.removeEventListener('keydown', onKey);
    }

    document.addEventListener('DOMContentLoaded', function () {
        $('exerciseDemoModal').addEventListener('click', function (e) {
            if (e.target === this) closeExerciseDemo();
        });
    });

    Object.assign(window, {
        openExerciseDemo: openExerciseDemo, closeExerciseDemo: closeExerciseDemo,
        openDemoPicker: openDemoPicker, showDemoResults: showDemoResults, runDemoSearch: runDemoSearch,
        showDemoLinkForm: showDemoLinkForm, saveExerciseDemo: saveExerciseDemo, saveDemoLink: saveDemoLink,
        useDemoPreview: useDemoPreview, refreshExerciseDemoButtons: refreshExerciseDemoButtons,
        // for tests
        _demoSearch: {normalizeName: normalizeName, searchCatalog: searchCatalog, loadCatalog: loadCatalog},
    });
})();
