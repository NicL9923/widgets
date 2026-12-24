// Shared, deterministic state logic, exercised with Node's built-in test runner.
// Uses `var` for top-level constants so both QML JS imports and Node's vm context expose them.
var CONTRACT_VERSION = 1;
var ELEVATED_PERCENT = 70;
var CRITICAL_PERCENT = 85;
var MARK_PREFIX = "aiusage-mark-";
var REACHED_TYPES = [
    "rate_limit_reached", "workspace_owner_credits_depleted", "workspace_member_credits_depleted",
    "workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached"
];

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
            && (usageLevel(provider.maxUsedPercent) === "critical"
                || provider.ordinaryUsageAllowed === false
                || (provider.windows && provider.windows.some(window => !!window.rateLimitReachedType))));
    });
}

// Keep a period's alert through restarts, outages and transient drops below the threshold.
// Compare reset instants so a timezone change cannot turn one period into two.
function usageAlerts(providers, now, savedHistory) {
    const history = Object.create(null);
    const alerts = [];
    try {
        const saved = JSON.parse(savedHistory);
        if (saved && typeof saved === "object" && !Array.isArray(saved)) {
            for (const key of Object.keys(saved)) {
                if (Number.isFinite(saved[key]) && saved[key] > now)
                    history[key] = saved[key];
            }
        }
    } catch (error) {
        // A corrupt setting only costs the record of past alerts.
    }
    for (const provider of providers) {
        if (!provider.hasReading || provider.stale || provider.error != null)
            continue;
        for (const window of provider.windows) {
            if (window.aheadOfPace !== true && usageLevel(window.usedPercent) !== "critical")
                continue;
            const reset = Date.parse(window.resetsAt);
            if (!(reset > now))
                continue;
            // Keep the persisted session key across the Antigravity 5h rename.
            const label = provider.id === "antigravity"
                ? window.label.replace(/^5h(?=$| [(])/, "Session") : window.label;
            const key = JSON.stringify([provider.id, label, reset]);
            if (history[key] !== undefined)
                continue;
            history[key] = reset;
            alerts.push({provider: provider, window: window});
        }
    }
    return {alerts: alerts, history: JSON.stringify(history)};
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

function remainingPercent(usedPercent) {
    return percent(usedPercent) ? 100 - usedPercent : null;
}

// currentProvider has already removed expired windows. A provider may report
// multiple weekly pools, so show whichever has the least capacity left.
function weeklySummary(windows) {
    return windows.reduce(function(best, window) {
        if (window.isWeeklySummary === true && (!best || window.usedPercent > best.usedPercent))
            return window;
        return best;
    }, null);
}

// Lead with the limit the panel shows. Without a weekly summary, lead with the provider's
// primary window; the caller always prints the headline's label, so it cannot pass as weekly.
function splitWindows(provider) {
    if (!provider || !provider.hasReading || !Array.isArray(provider.windows))
        return {headline: null, others: []};
    const headline = weeklySummary(provider.windows)
        || selectPrimaryWindow(provider.windows, provider.primaryLabel, provider.primaryUsedPercent);
    const index = provider.windows.indexOf(headline);
    return {headline: headline, others: provider.windows.filter((_, position) => position !== index)};
}

// One "updated" time stands for every current reading, so report the oldest. Stale readings
// carry their own age.
function oldestCheck(providers) {
    return providers.reduce(function(oldest, provider) {
        if (!provider.hasReading || provider.stale || isNaN(Date.parse(provider.checkedAt)))
            return oldest;
        return oldest === "" || Date.parse(provider.checkedAt) < Date.parse(oldest)
            ? provider.checkedAt : oldest;
    }, "");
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
    if (!provider || !Array.isArray(provider.windows))
        return provider;
    // Both the popup and the tooltip use this view. A cached percentage can be useful
    // after an outage, but past restrictions and pace are not current advice.
    if (!provider.hasReading || provider.stale || provider.error != null) {
        provider = Object.assign({}, provider, {
            stale: provider.hasReading,
            ordinaryUsageAllowed: null,
            windows: provider.windows.map(window => Object.assign({}, window, {
                rateLimitReachedType: null, aheadOfPace: null
            }))
        });
    }
    const current = provider.windows.filter(function(window) {
        return !hasWindowReset(window, now);
    });
    if (current.length === provider.windows.length)
        return provider;
    if (current.length === 0) {
        return Object.assign({}, provider, {
            windows: [],
            ordinaryUsageAllowed: null,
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
        stale: !!provider.stale || provider.error != null,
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
                || typeof provider.displayName !== "string" || typeof provider.checkedAt !== "string"
                || typeof provider.stale !== "boolean"
                || (provider.error != null && typeof provider.error !== "string")
                || (provider.ordinaryUsageAllowed != null && typeof provider.ordinaryUsageAllowed !== "boolean")
                || !validBankedResets(provider.bankedResets))
            throw new Error("Invalid provider response");
        ids[provider.id] = true;
        provider.windows.forEach(function(window) {
            if (!window || typeof window.label !== "string" || !percent(window.usedPercent)
                    || (window.windowDurationMins != null
                        && (!Number.isInteger(window.windowDurationMins) || window.windowDurationMins < 0))
                    || (window.resetsAt != null && typeof window.resetsAt !== "string")
                    || (window.isPrimary != null && typeof window.isPrimary !== "boolean")
                    || (window.isWeeklySummary != null && typeof window.isWeeklySummary !== "boolean")
                    || (window.isWeeklySummary === true && window.windowDurationMins != null
                        && window.windowDurationMins !== 10080)
                    || (window.aheadOfPace != null && typeof window.aheadOfPace !== "boolean")
                    || (window.rateLimitReachedType != null && typeof window.rateLimitReachedType !== "string"))
                throw new Error("Invalid usage window");
            if (window.rateLimitReachedType != null && !REACHED_TYPES.includes(window.rateLimitReachedType))
                window.rateLimitReachedType = null;
        });
        const hasReading = provider.windows.length > 0;
        if (hasReading && (!percent(provider.primaryUsedPercent)
                || !provider.windows.some(function(window) {
                    return window.label === provider.primaryLabel
                        && window.usedPercent === provider.primaryUsedPercent;
                })))
            throw new Error("Invalid primary reading");
        if (!hasReading && (provider.primaryUsedPercent != null || provider.primaryLabel != null))
            throw new Error("Invalid primary reading");
        return Object.assign({}, provider, {
            hasReading: hasReading,
            stale: hasReading && (provider.stale || provider.error != null),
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
