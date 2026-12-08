// Shared, deterministic state logic, exercised with Node's built-in test runner.
// Uses `var` for top-level constants so both QML JS imports and Node's vm context expose them.
var CONTRACT_VERSION = 1;
var ELEVATED_PERCENT = 70;
var CRITICAL_PERCENT = 85;
var MARK_PREFIX = "aiusage-mark-";

// Canonical provider order and metadata shared with the helper and macOS app.
var PROVIDERS = [
    {
        id: "codex",
        displayName: "Codex",
        enabledKey: "showCodex",
        panelKey: "showCodexInPanel",
        resetsUrl: "",
        resetsLabel: ""
    },
    {
        id: "claude",
        displayName: "Claude Code",
        enabledKey: "showClaude",
        panelKey: "showClaudeInPanel",
        // Claude Code does not report banked resets, and reading Claude's private usage endpoint
        // would mean handling its login token (see AGENTS.md), so link to the vendor's own page.
        resetsUrl: "https://claude.ai/settings/usage",
        resetsLabel: "Check resets on claude.ai"
    },
    {
        id: "grok",
        displayName: "Grok",
        enabledKey: "showGrok",
        panelKey: "showGrokInPanel",
        resetsUrl: "",
        resetsLabel: ""
    },
    {
        id: "antigravity",
        displayName: "Antigravity",
        enabledKey: "showAntigravity",
        panelKey: "showAntigravityInPanel",
        resetsUrl: "",
        resetsLabel: ""
    }
];

function providerById(providerId) {
    return PROVIDERS.find(function(provider) { return provider.id === providerId; }) || null;
}

function providerMarkPath(providerId) {
    const provider = providerById(providerId);
    // Kirigami.Icon looks a file's base name up in the icon theme first, so a plain
    // "claude.svg" draws the theme's Claude app icon (MacTahoe ships one) as a square.
    return provider ? "../icons/" + MARK_PREFIX + provider.id + ".svg" : "";
}

function resetsInfo(providerId) {
    const provider = providerById(providerId);
    if (!provider || !provider.resetsUrl)
        return null;
    return {url: provider.resetsUrl, label: provider.resetsLabel};
}

function usageLevel(value) {
    if (value >= CRITICAL_PERCENT)
        return "critical";
    if (value >= ELEVATED_PERCENT)
        return "elevated";
    return "normal";
}

function needsAttention(providers) {
    if (!Array.isArray(providers))
        return false;
    return providers.some(function(provider) {
        return !!(provider && provider.hasReading && !provider.stale
            && usageLevel(provider.maxUsedPercent) === "critical");
    });
}

function createRequests() {
    return {
        active: null,
        pending: null,
        request: function(command, generation) {
            if (!command) {
                this.pending = null;
                return null;
            }
            const next = {command: command, generation: generation};
            if (this.active) {
                // Repeated clicks and timer ticks share the current refresh. Only a
                // configuration change needs a follow-up with different inputs.
                if (generation !== this.active.generation)
                    this.pending = next;
                return null;
            }
            this.active = next;
            return next;
        },
        complete: function() {
            this.active = this.pending;
            this.pending = null;
            return this.active;
        }
    };
}

function percent(value) {
    return typeof value === "number" && isFinite(value) && value >= 0 && value <= 100;
}

function validBankedResets(banked) {
    if (banked === null || banked === undefined)
        return true;
    if (typeof banked !== "object" || Array.isArray(banked))
        return false;
    if (!Number.isInteger(banked.availableCount) || banked.availableCount < 0)
        return false;
    if (!Array.isArray(banked.credits))
        return false;
    return banked.credits.every(function(credit) {
        return credit && typeof credit === "object" && typeof credit.title === "string"
            && (credit.expiresAt === null || credit.expiresAt === undefined
                || typeof credit.expiresAt === "string");
    });
}

function hasWindowReset(window, now) {
    if (!window || typeof window.resetsAt !== "string" || window.resetsAt.length === 0
            || typeof now !== "number" || !isFinite(now))
        return false;
    const timestamp = new Date(window.resetsAt).getTime();
    return !isNaN(timestamp) && timestamp <= now;
}

function selectPrimaryWindow(windows, preferredLabel, preferredPercent) {
    if (!Array.isArray(windows) || windows.length === 0)
        return null;
    const flagged = windows.find(function(window) { return window.isPrimary === true; });
    if (flagged)
        return flagged;
    if (typeof preferredLabel === "string" && preferredLabel !== "") {
        if (percent(preferredPercent)) {
            const exact = windows.find(function(window) {
                return window.label === preferredLabel && window.usedPercent === preferredPercent;
            });
            if (exact)
                return exact;
        }
        const byLabel = windows.find(function(window) { return window.label === preferredLabel; });
        if (byLabel)
            return byLabel;
    }
    const timed = windows.filter(function(window) {
        return typeof window.windowDurationMins === "number"
            && isFinite(window.windowDurationMins) && window.windowDurationMins > 0;
    });
    if (timed.length > 0) {
        return timed.reduce(function(best, candidate) {
            if (candidate.windowDurationMins !== best.windowDurationMins)
                return candidate.windowDurationMins < best.windowDurationMins ? candidate : best;
            return candidate.usedPercent > best.usedPercent ? candidate : best;
        });
    }
    return windows.reduce(function(best, candidate) {
        return candidate.usedPercent > best.usedPercent ? candidate : best;
    });
}

function currentProvider(provider, now, expiredError) {
    if (!provider || !Array.isArray(provider.windows) || provider.windows.length === 0)
        return provider;
    const current = provider.windows.filter(function(window) {
        return !hasWindowReset(window, now);
    });
    if (current.length === provider.windows.length)
        return provider;
    if (current.length === 0) {
        return Object.assign({}, provider, {
            windows: [],
            hasReading: false,
            ok: false,
            stale: false,
            primaryLabel: null,
            primaryUsedPercent: null,
            maxUsedPercent: null,
            error: provider.error || expiredError || ""
        });
    }
    const primary = selectPrimaryWindow(current, provider.primaryLabel, provider.primaryUsedPercent);
    return Object.assign({}, provider, {
        windows: current,
        hasReading: true,
        stale: !!provider.stale || !!provider.error,
        primaryLabel: primary ? primary.label : null,
        primaryUsedPercent: primary ? primary.usedPercent : null,
        maxUsedPercent: Math.max.apply(null, current.map(window => window.usedPercent))
    });
}

function parsePayload(stdout) {
    const payload = JSON.parse(stdout);
    if (!payload || payload.version !== CONTRACT_VERSION || !Array.isArray(payload.providers))
        throw new Error("Unsupported helper response");
    const ids = Object.create(null);
    return payload.providers.map(function(provider) {
        if (!provider || typeof provider.id !== "string" || provider.id.length === 0
                || ids[provider.id] || !Array.isArray(provider.windows)
                || (provider.error !== null && provider.error !== undefined
                    && typeof provider.error !== "string")
                || !validBankedResets(provider.bankedResets))
            throw new Error("Invalid provider response");
        ids[provider.id] = true;
        provider.windows.forEach(function(window) {
            if (!window || typeof window.label !== "string" || !percent(window.usedPercent))
                throw new Error("Invalid usage window");
        });
        const hasReading = provider.windows.length > 0;
        if (hasReading && (!percent(provider.primaryUsedPercent)
                || !provider.windows.some(function(window) {
                    return window.label === provider.primaryLabel
                        && window.usedPercent === provider.primaryUsedPercent;
                })))
            throw new Error("Invalid primary reading");
        if (!hasReading && provider.primaryUsedPercent !== null
                && provider.primaryUsedPercent !== undefined)
            throw new Error("Invalid primary reading");
        return Object.assign({}, provider, {
            hasReading: hasReading,
            stale: hasReading && (!!provider.stale || !!provider.error),
            maxUsedPercent: hasReading
                ? Math.max.apply(null, provider.windows.map(window => window.usedPercent)) : null
        });
    });
}

function elapsedMinutes(iso, now) {
    if (typeof iso !== "string" || iso.length === 0 || typeof now !== "number" || !isFinite(now))
        return null;
    const timestamp = new Date(iso).getTime();
    return isNaN(timestamp) ? null : Math.max(0, Math.floor((now - timestamp) / 60000));
}

function resetMinutes(iso, now) {
    if (typeof iso !== "string" || iso.length === 0 || typeof now !== "number" || !isFinite(now))
        return null;
    const timestamp = new Date(iso).getTime();
    return isNaN(timestamp) ? null : Math.ceil((timestamp - now) / 60000);
}
