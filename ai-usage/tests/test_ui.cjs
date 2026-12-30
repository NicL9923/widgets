const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const {test} = require('node:test');

const state = vm.createContext({});
vm.runInContext(fs.readFileSync(require('node:path').join(__dirname, '../plasmoid/contents/ui/UsageState.js'), 'utf8'), state);

function provider(windows = [{label: 'Session', usedPercent: 12}]) {
    return {
        id: 'codex', displayName: 'Codex', checkedAt: '2026-11-02T12:00:00Z', stale: false,
        windows, ok: windows.length > 0, primaryLabel: windows[0]?.label, primaryUsedPercent: windows[0]?.usedPercent
    };
}
function parse(providers) {
    return state.parsePayload(JSON.stringify({version: 1, providers}));
}

test('polling and repeated manual refreshes share one active request', () => {
    const requests = state.createRequests();
    assert.equal(requests.request('poll', 1).command, 'poll');
    assert.equal(requests.request('refresh', 1), null);
    assert.equal(requests.request('poll', 1), null);
    assert.equal(requests.active.command, 'poll');
    assert.equal(requests.complete(), null);
    assert.equal(requests.request('refresh', 1).command, 'refresh');
});

test('configuration changes coalesce to the latest generation', () => {
    const requests = state.createRequests();
    requests.request('all providers', 1);
    requests.request('codex', 2);
    requests.request('claude', 3);
    assert.equal(requests.active.generation, 1);
    assert.equal(requests.complete().command, 'claude');
    assert.equal(requests.active.generation, 3);
    assert.equal(requests.complete(), null);
});

test('disabling all providers cancels pending work without accepting the old generation', () => {
    const requests = state.createRequests();
    requests.request('all providers', 1);
    requests.request('codex', 2);
    requests.request(null, 3);
    assert.notEqual(requests.active.generation, 3);
    assert.equal(requests.complete(), null);
    assert.equal(requests.request('all providers', 4).generation, 4);
});

test('serialized failed refresh keeps the last reading usable and stale', () => {
    const reading = parse([{...provider(), ok: false, error: 'offline', stale: true}])[0];
    assert.equal(reading.hasReading, true);
    assert.equal(reading.stale, true);
    assert.equal(reading.primaryUsedPercent, 12);
});

test('an unavailable provider has no fabricated percentage', () => {
    const reading = parse([{...provider([]), id: 'grok', error: 'No usage yet'}])[0];
    assert.equal(reading.hasReading, false);
    assert.equal(reading.maxUsedPercent, null);
});

test('remaining percentages preserve precision and distinguish exhausted from unavailable', () => {
    assert.equal(state.remainingPercent(0), 100);
    assert.equal(state.remainingPercent(85.25), 14.75);
    assert.equal(state.remainingPercent(100), 0);
    for (const invalid of [undefined, null, '0', NaN, -1, 101])
        assert.equal(state.remainingPercent(invalid), null);
});

test('the panel uses the tightest current weekly pool and keeps 5h limits in details', () => {
    const week = {isWeeklySummary: true, windowDurationMins: 10080};
    const [reading] = parse([{...provider([
        {label: '5h', usedPercent: 99, windowDurationMins: 300},
        {...week, label: 'Weekly (A)', usedPercent: 0, resetsAt: '2026-11-08T12:00:00Z'},
        {...week, label: 'Weekly (B)', usedPercent: 90, resetsAt: '2026-11-07T12:00:00Z'},
    ]), id: 'antigravity', stale: true}]);
    const at = iso => state.currentProvider(reading, Date.parse(iso), 'Expired');
    const first = at('2026-11-07T11:59:59Z');
    assert.equal(first.windows.length, 3);
    assert.equal(state.weeklySummary(first.windows).usedPercent, 90);
    assert.equal(state.weeklySummary(at('2026-11-07T12:00:00Z').windows).usedPercent, 0);
    assert.equal(state.weeklySummary(at('2026-11-08T12:00:00Z').windows), null);
});

test('Antigravity panel ring stays on the Gemini weekly window even when third-party usage is higher', () => {
    const [reading] = parse([{...provider([
        {label: '5h (Gemini Models)', usedPercent: 7, windowDurationMins: 300, isWeeklySummary: false},
        {label: 'Weekly (Gemini Models)', usedPercent: 9, windowDurationMins: 10080, isWeeklySummary: true, resetsAt: '2026-11-08T12:00:00Z'},
        {label: 'Weekly (Claude and GPT models)', usedPercent: 50, windowDurationMins: 10080, isWeeklySummary: false, resetsAt: '2026-11-09T12:00:00Z'},
    ]), id: 'antigravity'}]);
    const active = state.currentProvider(reading, Date.parse('2026-11-07T12:00:00Z'), 'Expired');
    assert.equal(state.weeklySummary(active.windows).label, 'Weekly (Gemini Models)');
    assert.equal(state.weeklySummary(active.windows).usedPercent, 9);
    const expiredGemini = state.currentProvider(reading, Date.parse('2026-11-08T12:00:00Z'), 'Expired');
    assert.equal(state.weeklySummary(expiredGemini.windows), null);
});

test('the panel requires an explicit weekly summary, even for seven-day windows', () => {
    const [reading] = parse([provider([
        {label: 'Weekly', usedPercent: 10, windowDurationMins: 10080},
        {label: 'Weekly (Fable)', usedPercent: 100, windowDurationMins: 10080, isWeeklySummary: false},
        {label: 'Other', usedPercent: 2, isWeeklySummary: null}
    ])]);
    assert.equal(state.weeklySummary(reading.windows), null);
    assert.equal(state.weeklySummary([]), null);
    const [legacy] = parse([provider([{label: 'Weekly', usedPercent: 100, isWeeklySummary: true}])]);
    assert.equal(state.weeklySummary(legacy.windows).usedPercent, 100);
    for (const fields of [{isWeeklySummary: 1}, {isWeeklySummary: true, windowDurationMins: 300}])
        assert.throws(() => parse([provider([{label: 'Weekly', usedPercent: 20, ...fields}])]), /Invalid usage window/);
});

test('secondary limit warning data does not change the session reading', () => {
    const reading = parse([provider([
        {label: 'Session', usedPercent: 12},
        {label: 'Weekly', usedPercent: 98},
        {label: 'Spark', usedPercent: 90}
    ])])[0];
    assert.equal(reading.primaryUsedPercent, 12);
    assert.equal(reading.maxUsedPercent, 98);
});

test('malformed helper output cannot replace a last-good reading', () => {
    for (const raw of ['null', '{}', '{"version":2,"providers":[]}', '{"version":1,"providers":{}}'])
        assert.throws(() => state.parsePayload(raw));
    assert.throws(() => parse([provider(), provider()]));
    for (const value of [null, '12', -1, 101])
        assert.throws(() => parse([provider([{label: 'Session', usedPercent: value}])]));
    assert.throws(() => parse([{...provider(), primaryUsedPercent: 42}]));
    assert.throws(() => parse([{...provider(), id: ''}]));
    assert.throws(() => parse([{...provider([]), id: 'grok', primaryUsedPercent: 10}]));
    assert.throws(() => parse([{...provider(), error: {message: 'bad'}}]));
    for (const badBanked of [
        'nope',
        {availableCount: -1, credits: []},
        {availableCount: 1.5, credits: []},
        {availableCount: 1, credits: 'bad'},
        {availableCount: 1, credits: [null]},
        {availableCount: 1, credits: [{title: 123}]},
    ])
        assert.throws(() => parse([{...provider(), bankedResets: badBanked}]));
});

test('prototype property names do not collide with provider duplicate detection', () => {
    const single = parse([{...provider(), id: 'toString'}]);
    assert.equal(single[0].id, 'toString');
    assert.throws(() => parse([{...provider(), id: 'toString'}, {...provider(), id: 'toString'}]));
});

test('relative timestamps handle invalid dates, future checks, and passed resets', () => {
    const now = Date.parse('2026-12-31T23:59:00Z');
    assert.equal(state.elapsedMinutes('2026-12-31T23:56:00Z', now), 3);
    assert.equal(state.elapsedMinutes('2027-01-01T00:01:00Z', now), 0);
    assert.equal(state.resetMinutes('2027-01-01T00:01:00Z', now), 2);
    assert.equal(state.resetMinutes('2026-12-31T23:59:00Z', now), 0);
    assert.equal(state.resetMinutes('2026-12-31T23:58:00Z', now), -1);
    for (const invalid of [null, '', 'not a date', 123456, true]) {
        assert.equal(state.resetMinutes(invalid, now), null);
        assert.equal(state.elapsedMinutes(invalid, now), null);
    }
    for (const badNow of [NaN, Infinity, '2026-12-31T23:59:00Z']) {
        assert.equal(state.resetMinutes('2027-01-01T00:01:00Z', badNow), null);
        assert.equal(state.elapsedMinutes('2026-12-31T23:56:00Z', badNow), null);
    }
});

test('relative timestamps use instants across daylight saving changes', () => {
    const now = Date.parse('2026-11-01T01:30:00-05:00');
    assert.equal(state.resetMinutes('2026-11-01T01:30:00-06:00', now), 60);
});

test('usage levels and attention status share one threshold definition', () => {
    assert.equal(state.usageLevel(0), 'normal');
    assert.equal(state.usageLevel(state.ELEVATED_PERCENT - 0.1), 'normal');
    assert.equal(state.usageLevel(state.ELEVATED_PERCENT), 'elevated');
    assert.equal(state.usageLevel(state.CRITICAL_PERCENT - 0.1), 'elevated');
    assert.equal(state.usageLevel(state.CRITICAL_PERCENT), 'critical');

    assert.equal(state.needsAttention([{hasReading: true, stale: false, maxUsedPercent: state.CRITICAL_PERCENT}]), true);
    assert.equal(state.needsAttention([{hasReading: true, stale: false, maxUsedPercent: state.CRITICAL_PERCENT - 0.1}]), false);
    assert.equal(state.needsAttention([{hasReading: true, stale: true, maxUsedPercent: 95}]), false);
    assert.equal(state.needsAttention([{hasReading: false, stale: false, maxUsedPercent: 95}]), false);
});

test('finished windows are dropped on clock tick and primary selection matches helper rules', () => {
    const now = Date.parse('2026-11-02T12:00:00Z');
    const reading = parse([{
        ...provider(), id: 'antigravity',
        primaryLabel: 'Session (Gemini)',
        primaryUsedPercent: 5,
        windows: [
            {label: 'Session (Gemini)', usedPercent: 5, windowDurationMins: 300, resetsAt: '2026-11-02T12:00:00Z', isPrimary: false},
            {label: 'Weekly (Gemini)', usedPercent: 10, windowDurationMins: 10080, resetsAt: '2026-11-09T12:00:00Z', isPrimary: false},
            {label: 'Session (Claude)', usedPercent: 80, windowDurationMins: 300, resetsAt: '2026-11-02T15:00:00Z', isPrimary: false},
        ]
    }])[0];

    const updated = state.currentProvider(reading, now, 'Reset time passed; awaiting refresh');
    assert.equal(updated.hasReading, true);
    assert.deepEqual(Array.from(updated.windows, w => w.label), ['Weekly (Gemini)', 'Session (Claude)']);
    assert.equal(updated.primaryLabel, 'Session (Claude)');
    assert.equal(updated.primaryUsedPercent, 80);
    assert.equal(updated.maxUsedPercent, 80);

    const allExpired = state.currentProvider(reading, Date.parse('2026-11-10T00:00:00Z'), 'Reset time passed; awaiting refresh');
    assert.equal(allExpired.hasReading, false);
    assert.equal(allExpired.ok, false);
    assert.equal(allExpired.stale, false);
    assert.equal(allExpired.primaryUsedPercent, null);
    assert.equal(allExpired.maxUsedPercent, null);
    assert.equal(allExpired.windows.length, 0);
    assert.equal(allExpired.error, 'Reset time passed; awaiting refresh');
    assert.equal(state.needsAttention([allExpired]), false);
});

test('expired reading preserves an existing refresh error over the generic reset message', () => {
    const reading = parse([{
        ...provider(), ok: false,
        stale: true,
        error: 'offline',
        primaryLabel: 'Session',
        primaryUsedPercent: 90,
        windows: [{label: 'Session', usedPercent: 90, resetsAt: '2026-11-02T11:00:00Z', isPrimary: true}]
    }])[0];

    const updated = state.currentProvider(reading, Date.parse('2026-11-02T12:00:00Z'), 'Reset time passed; awaiting refresh');
    assert.equal(updated.hasReading, false);
    assert.equal(updated.error, 'offline');
});

test('provider marks use names no icon theme ships', () => {
    // Kirigami.Icon prefers a theme icon with the file's base name, so "claude.svg" rendered
    // MacTahoe's Claude app icon as a solid square.
    const dir = path.join(__dirname, '../plasmoid/contents/icons');
    assert.equal(state.providerMarkPath('unknown'), '');
    const expectedFiles = new Set();
    for (const provider of state.PROVIDERS) {
        const markPath = state.providerMarkPath(provider.id);
        assert.equal(markPath, `../icons/${state.MARK_PREFIX}${provider.id}.svg`);
        const fileName = path.basename(markPath);
        expectedFiles.add(fileName);
        assert.ok(fs.existsSync(path.join(dir, fileName)), provider.id);
    }
    for (const name of fs.readdirSync(dir)) {
        assert.match(name, new RegExp(`^${state.MARK_PREFIX}`));
        assert.ok(expectedFiles.has(name), `unregistered mark file: ${name}`);
    }
});

test('resetsInfo exposes vendor reset links only for providers that define one', () => {
    const claude = state.resetsInfo('claude');
    assert.equal(claude.url, 'https://claude.ai/settings/usage');
    assert.equal(claude.label, 'Check resets on claude.ai');
    assert.equal(state.resetsInfo('codex'), null);
    assert.equal(state.resetsInfo('unknown'), null);
});

test('shared report fixtures have the same acceptance rules on Plasma and macOS', () => {
    const cases = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/contract_cases.json'), 'utf8'));
    for (const {name, valid, report} of cases) {
        const decode = () => state.parsePayload(JSON.stringify(report));
        if (valid)
            assert.doesNotThrow(decode, name);
        else
            assert.throws(decode, /Invalid|Unsupported/, name);
    }
});

test('malformed provider and window metadata fail closed', () => {
    for (const field of ['displayName', 'checkedAt', 'stale']) {
        for (const value of [undefined, null, 1])
            assert.throws(() => parse([{...provider(), [field]: value}]), /Invalid provider/);
    }
    assert.throws(() => parse([{...provider(), ordinaryUsageAllowed: 'no'}]), /Invalid provider/);
    assert.throws(() => parse([{...provider([]), primaryLabel: 'Weekly'}]), /Invalid primary/);
    for (const fields of [{isPrimary: 1}, {aheadOfPace: 'true'}, {rateLimitReachedType: false},
        {windowDurationMins: 1.5}, {windowDurationMins: -1}, {resetsAt: 10}]) {
        assert.throws(() => parse([provider([{label: 'Weekly', usedPercent: 10, ...fields}])]),
            /Invalid usage window/);
    }
});

test('unknown access is distinct from denied access or an explicit limit', () => {
    const raw = provider([{label: 'Weekly', usedPercent: 20, rateLimitReachedType: null, aheadOfPace: null}]);
    const [unknown] = parse([{...raw, ordinaryUsageAllowed: null}]);
    assert.equal(state.needsAttention([unknown]), false);
    const [denied] = parse([{...raw, ordinaryUsageAllowed: false}]);
    assert.equal(state.needsAttention([denied]), true);
    assert.equal(denied.primaryUsedPercent, 20);
    const [reached] = parse([provider([{...raw.windows[0], rateLimitReachedType: 'rate_limit_reached'}])]);
    assert.equal(state.needsAttention([reached]), true);
    assert.equal(state.needsAttention([{...reached, stale: true}]), false);
});

test('alerts group eligible windows and remember the same reset across polls, time zones and outages', () => {
    const now = Date.parse('2026-11-02T12:00:00Z');
    const weekly = {label: 'Weekly', usedPercent: 85, resetsAt: '2026-11-09T12:00:00Z'};
    const session = {label: 'Session', usedPercent: 42, aheadOfPace: true, resetsAt: '2026-11-02T15:00:00Z'};
    const readings = parse([provider([weekly, session])]);
    const first = state.usageAlerts(readings, now, '');
    assert.deepEqual(Array.from(first.alerts, alert => alert.window.label), ['Weekly', 'Session']);
    assert.equal(first.alerts[0].provider.displayName, 'Codex');
    const outage = state.usageAlerts([], now, first.history);
    const again = parse([provider([{...weekly, resetsAt: '2026-11-09T07:00:00-05:00'}, {...session, usedPercent: 100}])]);
    assert.equal(state.usageAlerts(again, now, outage.history).alerts.length, 0);
    const next = parse([provider([weekly, {...session, resetsAt: '2026-11-02T20:00:00Z'}])]);
    const renewed = state.usageAlerts(next, Date.parse(session.resetsAt), first.history);
    assert.deepEqual(Array.from(renewed.alerts, alert => alert.window.label), ['Session']);
    assert.equal(state.usageAlerts([], Date.parse(weekly.resetsAt), renewed.history).history, '{}');
});

test('renaming Antigravity sessions to 5h preserves alerts per group and reset', () => {
    const now = Date.parse('2026-11-02T12:00:00Z');
    const reading = label => parse([{...provider([{label, usedPercent: 90, windowDurationMins: 300,
        resetsAt: '2026-11-02T15:00:00Z'}]), id: 'antigravity'}]);
    const first = state.usageAlerts(reading('Session (Gemini)'), now, '');
    assert.equal(first.alerts.length, 1);
    assert.equal(state.usageAlerts(reading('5h (Gemini)'), now, first.history).alerts.length, 0);
    assert.equal(state.usageAlerts(reading('5h (Claude and GPT)'), now, first.history).alerts.length, 1);
});

test('alerts require fresh provider readings, a future reset and either critical usage or fast consumption', () => {
    const now = Date.parse('2026-11-02T12:00:00Z');
    const future = {label: 'Session', usedPercent: 90, resetsAt: '2026-11-02T12:01:00Z'};
    for (const reading of [
        {...provider([future]), stale: true}, {...provider([future]), error: 'offline'}, provider([]),
        provider([{...future, usedPercent: 84.99}]), provider([{...future, resetsAt: undefined}]),
        provider([{...future, resetsAt: 'invalid'}]), provider([{...future, resetsAt: '2026-11-02T12:00:00Z'}])
    ]) {
        assert.equal(state.usageAlerts(parse([reading]), now, '{}').alerts.length, 0);
    }
    for (const history of ['broken', 'null', '[]']) {
        const result = state.usageAlerts(parse([provider([future, future])]), now, history);
        assert.equal(result.alerts.length, 1);
    }
});

test('outdated access and pace indicators never appear on stale readings or a helper failure', () => {
    const weekly = {label: 'Weekly', usedPercent: 50, rateLimitReachedType: 'rate_limit_reached', aheadOfPace: true};
    const [reading] = parse([{...provider([weekly]), ordinaryUsageAllowed: false}]);
    for (const failure of [{stale: true}, {error: 'helper failed'}, {error: ''}]) {
        const current = state.currentProvider({...reading, ...failure}, Date.parse(reading.checkedAt));
        assert.equal(current.windows[0].usedPercent, 50);
        assert.equal(current.windows[0].rateLimitReachedType, null);
        assert.equal(current.windows[0].aheadOfPace, null);
        assert.equal(current.ordinaryUsageAllowed, null);
        assert.equal(state.needsAttention([current]), false);
    }
    assert.equal(reading.windows[0].aheadOfPace, true);
    assert.equal(reading.ordinaryUsageAllowed, false);
});

test('unrecognized restriction codes cannot announce a guessed limit', () => {
    const [reading] = parse([provider([{label: 'Weekly', usedPercent: 10, rateLimitReachedType: 'unknown'}])]);
    assert.equal(reading.windows[0].rateLimitReachedType, null);
    assert.equal(state.needsAttention([reading]), false);
});

test('an expired reading cannot assert the account is still blocked', () => {
    const reset = '2026-11-02T13:00:00Z';
    const [reading] = parse([{...provider([{label: 'Weekly', usedPercent: 80, resetsAt: reset}]),
        ordinaryUsageAllowed: false}]);
    assert.equal(state.currentProvider(reading, Date.parse(reset) - 1).ordinaryUsageAllowed, false);
    assert.equal(state.currentProvider(reading, Date.parse(reset)).ordinaryUsageAllowed, null);
});

test('a card leads with the weekly limit and lists every other limit once', () => {
    const [reading] = parse([provider([
        {label: '5h', usedPercent: 99, windowDurationMins: 300, isPrimary: true},
        {label: 'Weekly', usedPercent: 20, windowDurationMins: 10080, isWeeklySummary: true},
        {label: 'Weekly (Fable)', usedPercent: 60, windowDurationMins: 10080, isWeeklySummary: false},
    ])]);
    const {headline, others} = state.splitWindows(reading);
    assert.equal(headline.label, 'Weekly');
    assert.deepEqual(Array.from(others, window => window.label), ['5h', 'Weekly (Fable)']);
});

test('a card without a weekly summary leads with the primary window, and nothing without a reading', () => {
    const [monthly] = parse([provider([
        {label: 'Monthly', usedPercent: 30},
        {label: 'Weekly (Fable)', usedPercent: 60, windowDurationMins: 10080, isWeeklySummary: false},
    ])]);
    const split = state.splitWindows(state.currentProvider(monthly, 0, 'Expired'));
    assert.equal(split.headline.label, 'Monthly');
    assert.equal(split.others.length, 1);

    const [expiring] = parse([provider([{label: 'Weekly', usedPercent: 30, isWeeklySummary: true,
        resetsAt: '2026-11-08T12:00:00Z'}])]);
    const expired = state.currentProvider(expiring, Date.parse('2026-11-08T12:00:00Z'), 'Expired');
    for (const missing of [expired, parse([provider([])])[0], undefined]) {
        assert.equal(state.splitWindows(missing).headline, null);
        assert.equal(state.splitWindows(missing).others.length, 0);
    }
});

test('the shared update time is the oldest current reading and ignores stale or missing ones', () => {
    const reading = (checkedAt, extra) => Object.assign({hasReading: true, stale: false, checkedAt}, extra);
    assert.equal(state.oldestCheck([
        reading('2026-11-02T12:05:00Z'),
        // Earlier than the first despite the later wall-clock time.
        reading('2026-11-02T14:04:00+02:00'),
        reading('2026-11-01T00:00:00Z', {stale: true}),
        reading('2026-11-01T00:00:00Z', {hasReading: false}),
        reading('not a date'),
    ]), '2026-11-02T14:04:00+02:00');
    assert.equal(state.oldestCheck([reading('2026-11-01T00:00:00Z', {stale: true})]), '');
    assert.equal(state.oldestCheck([]), '');
});

function qmlFiles(dir) {
    const files = [];
    for (const entry of fs.readdirSync(dir, {withFileTypes: true})) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory())
            files.push(...qmlFiles(full));
        else if (entry.name.endsWith('.qml'))
            files.push(full);
    }
    return files;
}

test('every QML reference into UsageState.js exists on the loaded library', () => {
    const uiDir = path.join(__dirname, '../plasmoid/contents/ui');
    const importRe = /\bimport\s+["'](?:[^"']*\/)?UsageState\.js["']\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*)/g;
    const missing = [];
    let importedFiles = 0;
    let references = 0;

    for (const file of qmlFiles(uiDir)) {
        const source = fs.readFileSync(file, 'utf8').replace(
            /"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\/\/[^\n]*|\/\*[\s\S]*?\*\//g,
            match => (match.startsWith('/') ? match.replace(/[^\n]/g, ' ') : match)
        );
        const aliases = Array.from(source.matchAll(importRe), match => match[1]);
        if (aliases.length === 0)
            continue;
        importedFiles += 1;
        const refRe = new RegExp(
            `"(?:\\\\.|[^"\\\\])*"|'(?:\\\\.|[^'\\\\])*'|(?<![.\\w$])(${aliases.join('|')})\\s*\\.\\s*([A-Za-z_$][A-Za-z0-9_$]*)`,
            'g'
        );
        for (const match of source.matchAll(refRe)) {
            if (!match[2])
                continue;
            references += 1;
            if (!Object.prototype.hasOwnProperty.call(state, match[2])) {
                const line = source.slice(0, match.index).split('\n').length;
                missing.push(`${path.relative(uiDir, file)}:${line}: ${match[1]}.${match[2]}`);
            }
        }
    }

    assert.ok(importedFiles > 0, 'expected at least one QML file importing UsageState.js');
    assert.ok(references > 0, 'expected at least one UsageState reference in QML');
    assert.deepEqual(missing, []);
});
