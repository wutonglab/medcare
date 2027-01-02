"""Zero-PHI Report Portal v2 generator (`medcare build-index`) with manifest & auto-discovery modes."""
from __future__ import annotations

import datetime
import errno
import html
import html.parser
import json
import os
import re
import secrets
import stat
import sys
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

PORTAL_SCHEMA = "medcare.portal_index.v2"
PORTAL_GENERATED_MARKER = "<!-- medcare-portal-index:generated -->"
SUPPORTED_MANIFEST_VERSIONS = (1, 2)

_CLINICAL_DELIVERABLE_RE = re.compile(
    r'(?:<meta\b[^>]*\bname\s*=\s*["\']medcare-track["\']'
    r'|id\s*=\s*["\']medcare-reconcile-manifest["\']'
    r'|\bdata-mc-(?:claim|src|slice|lab-val|lab-table|evidence-role)\s*='
    r'|\bclass\s*=\s*["\'][^"\']*\b(?:paper|sheet)\b)',
    re.IGNORECASE,
)

DELIVERABLE_EXTENSIONS = frozenset({".html", ".htm", ".pdf", ".ics"})
ALLOWED_TARGET_EXTENSIONS = frozenset(
    {".html", ".htm", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".pdf", ".json", ".txt", ".ics"}
)
SKIP_SUBDIRS = frozenset({"assets", "static", "css", "js", "img", "images", "fonts", "__pycache__"})
VALID_CATEGORIES = frozenset({"family", "clinician", "expert", "tool"})

_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DATE_ISO_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_DATE_COMPACT_RE = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
_CASE_EXPLICIT_RE = re.compile(r"^(case[-_]?[a-z0-9]+)[-_](.+)$", re.IGNORECASE)
_SLUG_NUM_PREFIX_RE = re.compile(r"^([a-z][a-z0-9]{1,23})[-_](\d{2}[-_].+)$", re.IGNORECASE)
_SLUG_WORD_PREFIX_RE = re.compile(r"^([a-z][a-z0-9]{1,23})[-_](.+)$", re.IGNORECASE)
_LEAD_SEQ_RE = re.compile(r"^\d{1,3}[-_.\s]+")

_GENERIC_REPORT_PREFIXES = frozenset(
    {
        "family",
        "clinician",
        "clinical",
        "mdt",
        "expert",
        "visit",
        "card",
        "cards",
        "care",
        "report",
        "reports",
        "summary",
        "guide",
        "paper",
        "papers",
        "followup",
        "surveillance",
        "ward",
        "outpatient",
        "inpatient",
        "preop",
        "postop",
        "periop",
        "lab",
        "labs",
        "imaging",
        "dicom",
        "portal",
        "index",
        "draft",
        "final",
        "latest",
        "patient",
        "doctor",
        "physician",
        "surgical",
        "oncology",
        "icu",
        "nutrition",
        "tracker",
        "calendar",
        "schedule",
        "model",
        "pack",
        "tool",
        "sample",
        "synthetic",
    }
)

ICONS: dict[str, str] = {
    "shield": '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    "open": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
    "pdf": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><polyline points="9 15 12 18 15 15"/></svg>',
    "copy": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
    "search": '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>',
    "sun": '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>',
    "share": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg>',
    "msg": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
    "cube": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>',
    "calendar": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>',
    "layers": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
    "clock": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>',
    "chevron": '<svg xmlns="http://www.w3.org/2000/svg" class="chevron" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>',
    "history": '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>',
    "refresh": '<svg xmlns="http://www.w3.org/2000/svg" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10"/><path d="M20.49 15a9 9 0 0 1-14.85 3.36L1 14"/></svg>',
}

CSS = r"""
:root {
  color-scheme: light dark;
  --wt-accent-h: 210;
  --wt-accent-c: 0.095;
  --wt-accent: light-dark(oklch(0.46 var(--wt-accent-c) var(--wt-accent-h)), oklch(0.72 max(0, calc(var(--wt-accent-c) - 0.01)) var(--wt-accent-h)));
  --wt-accent-hover: light-dark(oklch(0.40 max(0, calc(var(--wt-accent-c) - 0.005)) var(--wt-accent-h)), oklch(0.78 max(0, calc(var(--wt-accent-c) - 0.015)) var(--wt-accent-h)));
  --wt-accent-soft: light-dark(oklch(0.95 0.016 var(--wt-accent-h)), oklch(0.24 0.028 var(--wt-accent-h)));
  --wt-accent-on: light-dark(oklch(0.99 0.002 var(--wt-accent-h)), oklch(0.14 0.01 var(--wt-accent-h)));

  --tier-1-ink: light-dark(oklch(0.44 0.085 178), oklch(0.74 0.09 178));
  --tier-1-bg: light-dark(oklch(0.955 0.018 178), oklch(0.23 0.028 178));
  --tier-2-ink: var(--wt-accent);
  --tier-2-bg: var(--wt-accent-soft);
  --tier-3-ink: light-dark(oklch(0.44 0.08 258), oklch(0.74 0.085 258));
  --tier-3-bg: light-dark(oklch(0.95 0.016 258), oklch(0.235 0.028 258));

  --wt-surface-0: light-dark(oklch(0.985 0.003 250), oklch(0.145 0.006 255));
  --wt-surface-1: light-dark(oklch(1 0 0), oklch(0.19 0.007 255));
  --wt-surface-2: light-dark(oklch(0.965 0.004 250), oklch(0.235 0.008 255));
  --wt-border-subtle: light-dark(oklch(0.89 0.006 250), oklch(0.28 0.008 255));
  --wt-border-strong: light-dark(oklch(0.75 0.008 250), oklch(0.42 0.01 255));

  --wt-text-primary: light-dark(oklch(0.2 0.008 250), oklch(0.955 0.004 255));
  --wt-text-secondary: light-dark(oklch(0.4 0.008 250), oklch(0.785 0.008 255));
  --wt-text-muted: light-dark(oklch(0.49 0.008 250), oklch(0.68 0.008 255));

  --wt-health-ok: light-dark(oklch(0.47 0.125 150), oklch(0.76 0.145 150));
  --wt-health-ok-bg: light-dark(oklch(0.955 0.022 150), oklch(0.24 0.035 150));

  --wt-font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans SC", "Microsoft YaHei", sans-serif;
  --wt-font-mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;

  --wt-radius-sm: 6px;
  --wt-radius-md: 10px;
  --wt-radius-lg: 14px;
  --wt-radius-pill: 9999px;
  --wt-ease-out: cubic-bezier(0.2, 0.8, 0.2, 1);
  --wt-dur-fast: 120ms;
  --wt-dur-base: 220ms;
}

[data-theme="light"] { color-scheme: light; }
[data-theme="dark"] { color-scheme: dark; }

@media (prefers-reduced-motion: reduce) {
  :root { --wt-dur-fast: 0ms; --wt-dur-base: 0ms; }
  *, *::before, *::after { transition-duration: 0ms !important; scroll-behavior: auto !important; }
}

*, *::before, *::after { box-sizing: border-box; }

[hidden],
.tier-card[hidden],
.report-row[hidden],
.stage-group[hidden],
.case-panel[hidden],
.empty-state[hidden] {
  display: none !important;
}

html, body {
  margin: 0;
  padding: 0;
  background: var(--wt-surface-0);
  color: var(--wt-text-primary);
  font-family: var(--wt-font-sans);
  font-synthesis: none;
  font-size: 15px;
  line-height: 1.55;
  -webkit-font-smoothing: antialiased;
  overflow-x: clip;
}

.num { font-variant-numeric: tabular-nums slashed-zero; }

.page {
  max-width: 1140px;
  margin: 0 auto;
  padding: 20px 20px 56px;
}

.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 16px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--wt-border-subtle);
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.brand-mark {
  width: 38px;
  height: 38px;
  border-radius: var(--wt-radius-md);
  background: var(--wt-accent-soft);
  color: var(--wt-accent);
  border: 1px solid var(--wt-border-subtle);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.brand-title {
  margin: 0;
  font-size: 1.24rem;
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.25;
}

.brand-sub {
  margin: 2px 0 0;
  font-size: 0.84rem;
  color: var(--wt-text-secondary);
}

.topbar-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 11px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-health-ok-bg);
  color: var(--wt-health-ok);
  font-size: 0.79rem;
  font-weight: 600;
  white-space: nowrap;
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
  flex-shrink: 0;
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 44px;
  padding: 0 12px;
  border-radius: var(--wt-radius-md);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  color: var(--wt-text-primary);
  font: inherit;
  font-size: 0.84rem;
  font-weight: 500;
  cursor: pointer;
  transition: border-color var(--wt-dur-fast) var(--wt-ease-out), background var(--wt-dur-fast) var(--wt-ease-out);
}

.icon-btn:hover {
  border-color: var(--wt-border-strong);
  background: var(--wt-surface-2);
}

.icon-btn:focus-visible,
.case-card-tab:focus-visible,
.filter-pill:focus-visible,
.btn:focus-visible,
.search-input:focus-visible,
.stage-summary:focus-visible,
.recent-link:focus-visible,
.cross-hit-btn:focus-visible {
  outline: 2px solid var(--wt-accent);
  outline-offset: 2px;
}

.case-overview-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin-top: 14px;
}

.case-card-tab {
  text-align: left;
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-height: 64px;
  min-width: 0;
  padding: 10px 13px;
  border-radius: var(--wt-radius-lg);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  color: var(--wt-text-primary);
  font: inherit;
  cursor: pointer;
  transition: border-color var(--wt-dur-fast) var(--wt-ease-out), background var(--wt-dur-fast) var(--wt-ease-out);
}

.case-card-tab:hover {
  border-color: var(--wt-border-strong);
  background: var(--wt-surface-2);
}

.case-card-tab[aria-selected="true"] {
  border-color: var(--wt-accent);
  background: var(--wt-accent-soft);
  box-shadow: inset 0 0 0 1px var(--wt-accent);
}

.case-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-width: 0;
}

.case-card-name {
  font-size: 0.96rem;
  font-weight: 700;
  overflow-wrap: anywhere;
}

.case-card-tab[aria-selected="true"] .case-card-name {
  color: var(--wt-accent);
}

.case-card-count {
  font-size: 0.77rem;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-surface-2);
  color: var(--wt-text-secondary);
  flex-shrink: 0;
}

.case-card-tab[aria-selected="true"] .case-card-count {
  background: var(--wt-accent);
  color: var(--wt-accent-on);
}

.case-card-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 8px;
  width: 100%;
  font-size: 0.79rem;
  color: var(--wt-text-secondary);
}

.recent-bar {
  margin-top: 12px;
  padding: 8px 12px;
  border-radius: var(--wt-radius-md);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 0.81rem;
}

.recent-bar[hidden] { display: none; }

.recent-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--wt-text-muted);
  font-weight: 600;
  white-space: nowrap;
}

.recent-links {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.recent-link {
  display: inline-flex;
  align-items: center;
  min-height: 34px;
  padding: 3px 10px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-surface-2);
  border: 1px solid var(--wt-border-subtle);
  color: var(--wt-text-primary);
  text-decoration: none;
  font-size: 0.8rem;
  font-weight: 500;
}

.recent-link:hover { border-color: var(--wt-border-strong); color: var(--wt-accent); }

.search-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  margin-top: 12px;
}

.search-wrap {
  position: relative;
  flex: 1 1 280px;
  max-width: 420px;
}

.search-icon {
  position: absolute;
  left: 12px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--wt-text-muted);
  pointer-events: none;
  display: inline-flex;
}

.search-input {
  width: 100%;
  min-height: 44px;
  padding: 8px 14px 8px 38px;
  border-radius: var(--wt-radius-md);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  color: var(--wt-text-primary);
  font: inherit;
  font-size: 0.88rem;
}

.search-input::placeholder { color: var(--wt-text-muted); }

.cross-hit-banner {
  font-size: 0.82rem;
  color: var(--wt-text-secondary);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.cross-hit-banner[hidden] { display: none; }

.cross-hit-btn {
  display: inline-flex;
  align-items: center;
  min-height: 36px;
  padding: 4px 10px;
  border-radius: var(--wt-radius-pill);
  border: 1px solid var(--wt-accent);
  background: var(--wt-accent-soft);
  color: var(--wt-accent);
  font: inherit;
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}

.case-banner {
  margin-top: 12px;
  padding: 14px 16px;
  border-radius: var(--wt-radius-lg);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
}

.case-banner-main { min-width: 0; flex: 1 1 320px; }

.case-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.case-name {
  margin: 0;
  font-size: 1.12rem;
  font-weight: 700;
  overflow-wrap: anywhere;
}

.chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-surface-2);
  border: 1px solid var(--wt-border-subtle);
  color: var(--wt-text-secondary);
  font-size: 0.77rem;
  font-weight: 600;
}

.chip-accent {
  background: var(--wt-accent-soft);
  border-color: transparent;
  color: var(--wt-accent);
}

.case-desc {
  margin: 5px 0 0;
  font-size: 0.86rem;
  color: var(--wt-text-secondary);
}

.case-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 12px;
  margin: 18px 0 10px;
}

.section-title {
  margin: 0;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 1.0rem;
  font-weight: 700;
}

.section-hint {
  font-size: 0.81rem;
  color: var(--wt-text-muted);
}

.tier-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}

.tier-card {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 12px;
  padding: 15px;
  min-width: 0;
  border-radius: var(--wt-radius-lg);
  border: 1px solid var(--wt-border-subtle);
  border-left: 4px solid var(--tier-ink, var(--wt-accent));
  background: var(--wt-surface-1);
}

.tier-card[data-tier="1"] { --tier-ink: var(--tier-1-ink); --tier-bg: var(--tier-1-bg); }
.tier-card[data-tier="2"] { --tier-ink: var(--tier-2-ink); --tier-bg: var(--tier-2-bg); }
.tier-card[data-tier="3"] { --tier-ink: var(--tier-3-ink); --tier-bg: var(--tier-3-bg); }

.tier-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.tier-badge-wrap {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.tier-num {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 24px;
  border-radius: var(--wt-radius-sm);
  background: var(--tier-bg, var(--wt-accent-soft));
  color: var(--tier-ink, var(--wt-accent));
  font-size: 0.77rem;
  font-weight: 800;
  flex-shrink: 0;
}

.tier-tag {
  font-size: 0.8rem;
  font-weight: 700;
  color: var(--tier-ink, var(--wt-accent));
}

.tier-date {
  font-size: 0.78rem;
  color: var(--wt-text-muted);
  white-space: nowrap;
}

.tier-audience-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin: 6px 0 3px;
}

.tier-audience {
  font-size: 0.79rem;
  color: var(--wt-text-muted);
  font-weight: 600;
}

.tier-status-note {
  font-size: 0.78rem;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-surface-2);
  color: var(--wt-text-secondary);
}

.tier-title {
  margin: 0;
  font-size: 0.98rem;
  font-weight: 700;
  line-height: 1.38;
  overflow-wrap: anywhere;
}

.tier-note {
  margin: 5px 0 0;
  font-size: 0.83rem;
  color: var(--wt-text-secondary);
  line-height: 1.48;
}

.btn-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 44px;
  max-width: 100%;
  padding: 8px 13px;
  border-radius: var(--wt-radius-md);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  color: var(--wt-text-primary);
  font: inherit;
  font-size: 0.83rem;
  font-weight: 600;
  text-decoration: none;
  cursor: pointer;
  white-space: nowrap;
  transition: background var(--wt-dur-fast) var(--wt-ease-out), border-color var(--wt-dur-fast) var(--wt-ease-out), color var(--wt-dur-fast) var(--wt-ease-out);
}

.btn:hover {
  background: var(--wt-surface-2);
  border-color: var(--wt-border-strong);
}

.btn-primary {
  background: var(--wt-accent);
  border-color: var(--wt-accent);
  color: var(--wt-accent-on);
}

.btn-primary:hover {
  background: var(--wt-accent-hover);
  border-color: var(--wt-accent-hover);
  color: var(--wt-accent-on);
}

.btn-subtle {
  background: var(--wt-surface-2);
  border-color: var(--wt-border-subtle);
  color: var(--wt-text-secondary);
}

.btn-subtle:hover {
  color: var(--wt-text-primary);
  border-color: var(--wt-border-strong);
}

.btn.copied {
  border-color: var(--wt-health-ok);
  background: var(--wt-health-ok-bg);
  color: var(--wt-health-ok);
}

.timeline-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  margin-bottom: 12px;
}

.filter-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.filter-pill {
  display: inline-flex;
  align-items: center;
  min-height: 40px;
  padding: 5px 12px;
  border-radius: var(--wt-radius-pill);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  color: var(--wt-text-secondary);
  font: inherit;
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}

.filter-pill:hover { border-color: var(--wt-border-strong); color: var(--wt-text-primary); }

.filter-pill[aria-pressed="true"] {
  background: var(--wt-accent-soft);
  border-color: var(--wt-accent);
  color: var(--wt-accent);
}

.stage-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.stage-group {
  border-radius: var(--wt-radius-lg);
  border: 1px solid var(--wt-border-subtle);
  background: var(--wt-surface-1);
  overflow: hidden;
}

.stage-summary {
  list-style: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 16px;
  min-height: 48px;
  background: var(--wt-surface-2);
  cursor: pointer;
  user-select: none;
}

.stage-summary::-webkit-details-marker { display: none; }

.stage-group[open] .stage-summary {
  border-bottom: 1px solid var(--wt-border-subtle);
}

.stage-title-wrap {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.chevron {
  color: var(--wt-text-muted);
  transition: transform var(--wt-dur-fast) var(--wt-ease-out);
  flex-shrink: 0;
}

.stage-group[open] .chevron { transform: rotate(180deg); }

.stage-title {
  font-size: 0.93rem;
  font-weight: 700;
}

.stage-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.stage-period {
  font-size: 0.79rem;
  color: var(--wt-text-muted);
  font-weight: 600;
}

.stage-badge {
  font-size: 0.78rem;
  font-weight: 600;
  padding: 2px 9px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-surface-1);
  border: 1px solid var(--wt-border-subtle);
  color: var(--wt-text-secondary);
}

.report-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px 18px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--wt-border-subtle);
}

.report-row:last-child { border-bottom: none; }

.report-info {
  flex: 1 1 320px;
  min-width: 0;
}

.report-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}

.report-date {
  font-size: 0.78rem;
  font-weight: 600;
  color: var(--wt-text-muted);
}

.report-tag {
  font-size: 0.77rem;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: var(--wt-radius-pill);
  background: var(--wt-surface-2);
  color: var(--wt-text-secondary);
}

.report-size {
  font-size: 0.78rem;
  color: var(--wt-text-muted);
}

.report-title {
  margin: 0;
  font-size: 0.94rem;
  font-weight: 700;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.report-desc {
  margin: 4px 0 0;
  font-size: 0.82rem;
  color: var(--wt-text-secondary);
  overflow-wrap: anywhere;
}

.report-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.empty-state {
  margin-top: 16px;
  padding: 28px 18px;
  text-align: center;
  color: var(--wt-text-secondary);
  border: 1px dashed var(--wt-border-strong);
  border-radius: var(--wt-radius-lg);
  background: var(--wt-surface-1);
}

.empty-title {
  margin: 0 0 6px;
  font-size: 1.02rem;
  font-weight: 700;
  color: var(--wt-text-primary);
}

.empty-desc {
  margin: 0 auto 14px;
  max-width: 540px;
  font-size: 0.86rem;
  color: var(--wt-text-secondary);
}

.footer {
  margin-top: 30px;
  padding-top: 16px;
  border-top: 1px solid var(--wt-border-subtle);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px 16px;
  font-size: 0.79rem;
  color: var(--wt-text-muted);
}

.toast {
  position: fixed;
  left: 50%;
  bottom: 24px;
  transform: translateX(-50%) translateY(16px);
  opacity: 0;
  pointer-events: none;
  padding: 10px 16px;
  border-radius: var(--wt-radius-pill);
  background: light-dark(oklch(0.2 0.008 250), oklch(0.955 0.004 255));
  color: light-dark(oklch(0.985 0.003 250), oklch(0.145 0.006 255));
  font-size: 0.84rem;
  font-weight: 600;
  z-index: 50;
  transition: opacity var(--wt-dur-fast) var(--wt-ease-out), transform var(--wt-dur-fast) var(--wt-ease-out);
}

.toast.show {
  opacity: 1;
  transform: translateX(-50%) translateY(0);
}

@media (max-width: 960px) {
  .tier-grid { grid-template-columns: 1fr; }
  .case-overview-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

@media (max-width: 640px) {
  .page { padding: 12px 12px 40px; }
  .topbar { padding-bottom: 12px; gap: 10px; }
  .brand-title { font-size: 1.05rem; }
  .status-pill { white-space: normal; }
  .case-overview-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 10px; }
  .case-card-tab { min-height: 54px; padding: 8px 10px; }
  .search-wrap { max-width: none; }
  .case-banner { padding: 12px; margin-top: 10px; }
  .section-head { margin: 14px 0 8px; }
  .tier-card { padding: 13px; gap: 10px; }
  .report-actions, .btn-row { width: 100%; }
  .btn { flex: 1 1 auto; white-space: normal; text-align: center; }
}
"""

JS_TEMPLATE = r"""
(() => {
  const SCOPE_KEY = __SCOPE_KEY__;
  const root = document.documentElement;
  const savedTheme = (() => { try { return localStorage.getItem('medcare-portal-theme'); } catch { return null; } })();
  if (savedTheme === 'light' || savedTheme === 'dark') {
    root.setAttribute('data-theme', savedTheme);
  }

  const themeBtn = document.getElementById('theme-toggle');
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const cur = root.getAttribute('data-theme');
      const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
      const next = cur ? (cur === 'dark' ? 'light' : 'dark') : (prefersDark ? 'light' : 'dark');
      root.setAttribute('data-theme', next);
      try { localStorage.setItem('medcare-portal-theme', next); } catch {}
    });
  }

  const toast = document.getElementById('toast');
  let toastTimer = null;
  function showToast(msg) {
    if (!toast) return;
    toast.textContent = msg;
    toast.classList.add('show');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200);
  }

  function fallbackCopy(text) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    document.body.removeChild(ta);
    return ok;
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(() => true).catch(() => fallbackCopy(text));
    }
    return Promise.resolve(fallbackCopy(text));
  }

  const recentBar = document.getElementById('recent-bar');
  const recentLinks = document.getElementById('recent-links');
  const VALID_TRACKED_HREFS = new Set(Array.from(document.querySelectorAll('a[data-track-title]')).map((a) => a.getAttribute('href')).filter(Boolean));
  function isSafeHref(h) {
    return typeof h === 'string' && h.startsWith('/') && !h.startsWith('//') && VALID_TRACKED_HREFS.has(h);
  }
  function loadRecent() {
    try {
      const stored = localStorage.getItem(SCOPE_KEY);
      if (!stored) return [];
      const raw = JSON.parse(stored);
      if (!Array.isArray(raw)) {
        try { localStorage.removeItem(SCOPE_KEY); } catch {}
        return [];
      }
      const seen = new Set();
      const filtered = raw.filter((item) => {
        if (
          !item
          || typeof item.title !== 'string'
          || !item.title
          || typeof item.href !== 'string'
          || !VALID_TRACKED_HREFS.has(item.href)
          || !isSafeHref(item.href)
          || seen.has(item.href)
        ) {
          return false;
        }
        seen.add(item.href);
        return true;
      }).slice(0, 3).map((item) => ({ title: item.title, href: item.href }));
      if (filtered.length !== raw.length) {
        try {
          if (filtered.length) {
            localStorage.setItem(SCOPE_KEY, JSON.stringify(filtered));
          } else {
            localStorage.removeItem(SCOPE_KEY);
          }
        } catch {}
      }
      return filtered;
    } catch {
      try { localStorage.removeItem(SCOPE_KEY); } catch {}
      return [];
    }
  }
  function renderRecent() {
    if (!recentBar || !recentLinks) return;
    const list = loadRecent().filter((item) => item && typeof item.href === 'string' && VALID_TRACKED_HREFS.has(item.href));
    recentLinks.replaceChildren();
    if (!list.length) {
      recentBar.hidden = true;
      return;
    }
    list.forEach((item) => {
      const a = document.createElement('a');
      a.className = 'recent-link';
      a.href = item.href;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = item.title.length > 26 ? item.title.slice(0, 26) + '...' : item.title;
      recentLinks.appendChild(a);
    });
    recentBar.hidden = false;
  }
  function recordRecent(title, href) {
    if (!title || typeof href !== 'string' || !VALID_TRACKED_HREFS.has(href) || !isSafeHref(href)) return;
    const list = loadRecent().filter((x) => x.href !== href);
    list.unshift({ title, href });
    try { localStorage.setItem(SCOPE_KEY, JSON.stringify(list.slice(0, 3))); } catch {}
    renderRecent();
  }
  renderRecent();

  document.addEventListener('click', (ev) => {
    const reloadBtn = ev.target.closest('[data-reload]');
    if (reloadBtn) {
      window.location.reload();
      return;
    }
    const trackLink = ev.target.closest('a[data-track-title]');
    if (trackLink) {
      recordRecent(trackLink.getAttribute('data-track-title'), trackLink.getAttribute('href'));
      return;
    }
    const btn = ev.target.closest('[data-copy-path], [data-copy-self]');
    if (btn) {
      const url = btn.hasAttribute('data-copy-self')
        ? window.location.href.split('#')[0]
        : new URL(btn.getAttribute('data-copy-path'), window.location.origin).href;
      const prefix = btn.getAttribute('data-share-prefix') || '';
      const payload = prefix ? (prefix + url) : url;
      copyText(payload).then((ok) => {
        if (ok) {
          btn.classList.add('copied');
          const span = btn.querySelector('span');
          const prev = span ? span.textContent : '';
          if (span) span.textContent = '已复制';
          setTimeout(() => {
            btn.classList.remove('copied');
            if (span) span.textContent = prev;
          }, 1500);
          showToast(prefix ? '转发话术与链接已复制' : '链接已复制，可直接粘贴发送');
        } else {
          showToast('复制失败，请长按打开按钮复制链接');
        }
      });
      return;
    }
    const pill = ev.target.closest('[data-filter-cat]');
    if (pill) {
      const panel = pill.closest('[data-case-panel]');
      if (!panel) return;
      panel.querySelectorAll('[data-filter-cat]').forEach((b) => {
        b.setAttribute('aria-pressed', b === pill ? 'true' : 'false');
      });
      panel.setAttribute('data-active-cat', pill.getAttribute('data-filter-cat'));
      applyFilters();
      return;
    }
    const toggleBtn = ev.target.closest('[data-toggle-stages]');
    if (toggleBtn) {
      const panel = toggleBtn.closest('[data-case-panel]');
      if (!panel) return;
      const groups = Array.from(panel.querySelectorAll('[data-stage-group]'));
      const anyClosed = groups.some((g) => !g.open);
      groups.forEach((g) => { g.open = anyClosed; });
      toggleBtn.textContent = anyClosed ? '收起历史阶段' : '展开全部历史';
      return;
    }
    const crossBtn = ev.target.closest('[data-jump-case]');
    if (crossBtn) {
      activateCase(crossBtn.getAttribute('data-jump-case'), true);
    }
  });

  const tabs = Array.from(document.querySelectorAll('[data-case-tab]'));
  const panels = Array.from(document.querySelectorAll('[data-case-panel]'));
  const searchInput = document.getElementById('portal-search');
  const crossBanner = document.getElementById('cross-hit-banner');

  function activateCase(caseId, updateHash) {
    if (!tabs.length) return;
    let matched = false;
    tabs.forEach((t) => {
      const on = t.getAttribute('data-case-tab') === caseId;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      if (on) matched = true;
    });
    const targetId = matched ? caseId : tabs[0].getAttribute('data-case-tab');
    if (!matched && tabs[0]) tabs[0].setAttribute('aria-selected', 'true');
    panels.forEach((p) => {
      p.hidden = p.getAttribute('data-case-panel') !== targetId;
    });
    if (updateHash && history.replaceState) {
      history.replaceState(null, '', '#' + targetId);
    }
    applyFilters();
  }

  tabs.forEach((t) => {
    t.addEventListener('click', () => activateCase(t.getAttribute('data-case-tab'), true));
  });

  function countMatchesInPanel(panel, q) {
    let n = 0;
    panel.querySelectorAll('.report-row').forEach((r) => {
      if ((r.getAttribute('data-searchable') || '').includes(q)) n += 1;
    });
    return n;
  }

  function applyFilters() {
    const q = (searchInput ? searchInput.value : '').trim().toLowerCase();
    const otherHits = [];

    panels.forEach((panel) => {
      if (panel.hidden) {
        if (q) {
          const hits = countMatchesInPanel(panel, q);
          if (hits > 0) {
            otherHits.push({
              id: panel.getAttribute('data-case-panel'),
              name: panel.getAttribute('data-case-name'),
              hits,
            });
          }
        }
        return;
      }
      const cat = panel.getAttribute('data-active-cat') || 'all';
      let visibleRows = 0;
      let visibleTiers = 0;

      panel.querySelectorAll('.tier-card').forEach((card) => {
        const hay = card.getAttribute('data-searchable') || '';
        const show = !q || hay.includes(q);
        card.hidden = !show;
        if (show) visibleTiers += 1;
      });

      panel.querySelectorAll('[data-stage-group]').forEach((st) => {
        let stageVisible = 0;
        st.querySelectorAll('.report-row').forEach((row) => {
          const hay = row.getAttribute('data-searchable') || '';
          const rCat = row.getAttribute('data-cat') || '';
          const hasPdf = row.getAttribute('data-has-pdf') === '1';
          const catOk = cat === 'all' || (cat === 'pdf' ? hasPdf : rCat === cat);
          const qOk = !q || hay.includes(q);
          const show = catOk && qOk;
          row.hidden = !show;
          if (show) {
            stageVisible += 1;
            visibleRows += 1;
          }
        });
        st.hidden = stageVisible === 0;
        if (stageVisible > 0 && (q || cat !== 'all')) {
          st.open = true;
        } else if (!q && cat === 'all') {
          st.open = st.getAttribute('data-default-open') === '1';
        }
      });

      const empty = panel.querySelector('[data-empty]');
      if (empty) empty.hidden = (visibleRows > 0) || (cat === 'all' && visibleTiers > 0);
    });

    if (crossBanner) {
      crossBanner.replaceChildren();
      if (q && otherHits.length) {
        const lbl = document.createElement('span');
        lbl.textContent = '其他病例也找到匹配：';
        crossBanner.appendChild(lbl);
        otherHits.forEach((h) => {
          const b = document.createElement('button');
          b.type = 'button';
          b.className = 'cross-hit-btn';
          b.setAttribute('data-jump-case', h.id);
          b.textContent = h.name + '（' + h.hits + ' 项）';
          crossBanner.appendChild(b);
        });
        crossBanner.hidden = false;
      } else {
        crossBanner.hidden = true;
      }
    }
  }

  if (searchInput) {
    searchInput.addEventListener('input', applyFilters);
    searchInput.addEventListener('keydown', (event) => {
      if (event.isComposing) return;
      if (event.key === 'Enter') {
        event.preventDefault();
        applyFilters();
      } else if (event.key === 'Escape') {
        searchInput.value = '';
        applyFilters();
      }
    });
  }

  if (tabs.length) {
    const hashId = (window.location.hash || '').replace(/^#/, '');
    activateCase(hashId || tabs[0].getAttribute('data-case-tab'), false);
    window.addEventListener('hashchange', () => {
      const h = (window.location.hash || '').replace(/^#/, '');
      if (h) activateCase(h, false);
    });
  } else {
    applyFilters();
  }
})();
"""


def _is_safe_segment(seg: str) -> bool:
    return (
        bool(seg)
        and seg not in (".", "..")
        and not seg.startswith(".")
        and "/" not in seg
        and "\\" not in seg
        and "\x00" not in seg
        and not any(ord(c) < 32 or ord(c) == 127 for c in seg)
    )


def _split_safe_rel_path(raw_rel: str) -> list[str]:
    if not isinstance(raw_rel, str) or not raw_rel.strip():
        raise ValueError(f"empty relative report path: {raw_rel!r}")
    if raw_rel.startswith("/") or "\\" in raw_rel or "\x00" in raw_rel:
        raise ValueError(f"unsafe report path rejected: {raw_rel!r}")
    parts = raw_rel.split("/")
    if not parts or not all(_is_safe_segment(p) for p in parts):
        raise ValueError(f"unsafe path segment in report href: {raw_rel!r}")
    return parts


def _validate_case_slug(raw_slug: str) -> str:
    slug = str(raw_slug or "").strip().lower()
    if not _SAFE_SLUG_RE.fullmatch(slug):
        raise ValueError(f"invalid case slug {raw_slug!r}; expected lowercase alphanumeric/hyphen/underscore")
    return slug


def encode_href(rel_path: str) -> str:
    parts = _split_safe_rel_path(rel_path)
    return "/" + "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in parts)


def format_size(nbytes: int) -> str:
    if nbytes >= 1024 * 1024:
        return f"{nbytes / (1024 * 1024):.1f} MB"
    if nbytes >= 1024:
        return f"{round(nbytes / 1024)} KB"
    return f"{nbytes} B"


def _open_dir_nofollow(raw_dir: str | Path) -> tuple[Path, int, os.stat_result]:
    raw_s = "" if raw_dir is None else str(raw_dir)
    if not raw_s.strip() or "\\" in raw_s or "\x00" in raw_s or any(ord(c) < 32 or ord(c) == 127 for c in raw_s):
        raise ValueError(f"invalid directory path: {raw_dir!r}")
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_dir!r}")
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_dir!r}")

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(str(Path(p.anchor)), os.O_RDONLY | o_dir)
    cur_label = Path(p.anchor)
    my_uid = os.geteuid()
    try:
        parts = p.parts[1:]
        for idx, part in enumerate(parts):
            nxt_label = cur_label / part
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc") and nxt_label.is_symlink():
                res_root = nxt_label.resolve(strict=True)
                nfd = os.open(str(res_root), os.O_RDONLY | o_dir | o_nofollow)
                os.close(cur_fd)
                cur_fd = nfd
                cur_label = res_root
                continue
            try:
                nfd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory component forbidden: {nxt_label}") from exc
                raise
            st = os.fstat(nfd)
            is_leaf = idx == len(parts) - 1
            if my_uid != 0 and st.st_uid not in (my_uid, 0):
                os.close(nfd)
                raise PermissionError(f"foreign directory ownership forbidden (uid={st.st_uid} != {my_uid}): {nxt_label}")
            if is_leaf:
                if st.st_mode & 0o002:
                    os.close(nfd)
                    raise PermissionError(f"world-writable directory forbidden: {nxt_label}")
            elif (st.st_mode & 0o002) and not (st.st_mode & stat.S_ISVTX):
                os.close(nfd)
                raise PermissionError(f"non-sticky world-writable ancestor directory forbidden: {nxt_label}")
            os.close(cur_fd)
            cur_fd = nfd
            cur_label = nxt_label

        leaf_st = os.fstat(cur_fd)
        if not stat.S_ISDIR(leaf_st.st_mode):
            raise ValueError(f"path is not a directory: {raw_dir}")
        proc_fd = Path(f"/proc/self/fd/{cur_fd}")
        resolved = Path(os.readlink(proc_fd)) if proc_fd.exists() else cur_label.resolve(strict=True)
        if resolved == Path("/") or any(
            resolved == Path(sp) or resolved.is_relative_to(Path(sp)) for sp in ("/proc", "/sys", "/dev")
        ):
            raise ValueError(f"unsafe system directory forbidden: {resolved}")
        return resolved, cur_fd, leaf_st
    except BaseException:
        os.close(cur_fd)
        raise


def _read_external_json_nofollow(raw_path: str | Path, *, label: str, max_bytes: int = 8_388_608) -> Any:
    raw_s = "" if raw_path is None else str(raw_path)
    if not raw_s.strip() or "\\" in raw_s or "\x00" in raw_s:
        raise ValueError(f"invalid {label} path: {raw_path!r}")
    p = Path(raw_s).expanduser()
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden in {label}: {raw_path!r}")
    if not p.is_absolute():
        p = Path.cwd() / p
    if ".." in p.parts:
        raise ValueError(f"unsafe parent traversal '..' forbidden in {label}: {raw_path!r}")
    if not _is_safe_segment(p.name):
        raise ValueError(f"invalid {label} filename: {p.name!r}")

    _, parent_fd, _ = _open_dir_nofollow(p.parent)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    ffd = -1
    try:
        try:
            ffd = os.open(p.name, os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden for {label}: {p}") from exc
            raise
        fst = os.fstat(ffd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError(f"{label} must be a regular file: {p}")
        if fst.st_size > max_bytes:
            raise ValueError(f"{label} exceeds size limit ({fst.st_size} > {max_bytes}): {p}")
        os.set_blocking(ffd, True)
        with os.fdopen(ffd, "rb") as f:
            ffd = -1
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"{label} exceeds size limit: {p}")
        return json.loads(data.decode("utf-8"))
    finally:
        if ffd >= 0:
            os.close(ffd)
        os.close(parent_fd)


def _read_rel_file_at_fd(
    root_fd: int,
    rel_parts: list[str],
    *,
    max_bytes: int = 262_144,
) -> tuple[os.stat_result, bytes]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    cur_fd = root_fd
    owns_cur = False
    ffd = -1
    try:
        for seg in rel_parts[:-1]:
            try:
                nfd = os.open(seg, os.O_RDONLY | o_dir | o_nofollow | o_nonblock, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"symlink or non-directory forbidden in report path: {'/'.join(rel_parts)}") from exc
                raise
            if owns_cur:
                os.close(cur_fd)
            cur_fd = nfd
            owns_cur = True
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                raise ValueError(f"non-directory segment in report path: {'/'.join(rel_parts)}")
        try:
            ffd = os.open(rel_parts[-1], os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"symlink forbidden at report target: {'/'.join(rel_parts)}") from exc
            raise
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular file forbidden at report target: {'/'.join(rel_parts)}")
        if max_bytes <= 0:
            return st, b""
        os.set_blocking(ffd, True)
        chunks: list[bytes] = []
        rem = min(st.st_size, max_bytes)
        while rem > 0:
            buf = os.read(ffd, min(65536, rem))
            if not buf:
                break
            chunks.append(buf)
            rem -= len(buf)
        return st, b"".join(chunks)
    finally:
        if ffd >= 0:
            os.close(ffd)
        if owns_cur:
            os.close(cur_fd)


def load_portal_aliases(aliases_file: str | Path | None, *, root_fd: int) -> dict[str, str]:
    if not aliases_file:
        return {}
    raw = _read_external_json_nofollow(aliases_file, label="aliases JSON")
    if not isinstance(raw, dict):
        raise ValueError("aliases JSON must be an object mapping alias -> filename")
    out: dict[str, str] = {}
    for alias, target in raw.items():
        if not isinstance(alias, str) or not isinstance(target, str):
            raise ValueError("aliases JSON keys and values must be strings")
        if not _is_safe_segment(alias) or not _is_safe_segment(target):
            raise ValueError(f"unsafe alias mapping rejected: {alias!r} -> {target!r}")
        a_ext = Path(alias).suffix.lower()
        t_ext = Path(target).suffix.lower()
        if (a_ext and a_ext not in ALLOWED_TARGET_EXTENSIONS) or t_ext not in ALLOWED_TARGET_EXTENSIONS:
            raise ValueError(f"disallowed extension in alias mapping: {alias!r} -> {target!r}")
        try:
            _read_rel_file_at_fd(root_fd, [target], max_bytes=0)
        except FileNotFoundError:
            pass
        out[alias] = target
    return out


def has_clinical_deliverable_markers(raw_bytes: bytes) -> bool:
    txt = raw_bytes.decode("utf-8", errors="replace")
    return bool(_CLINICAL_DELIVERABLE_RE.search(txt))


def _resolve_target_parts(rel_href: str, aliases: Mapping[str, str]) -> tuple[list[str], str]:
    parts = _split_safe_rel_path(rel_href)
    resolved_parts = [aliases[parts[0]]] if (len(parts) == 1 and parts[0] in aliases) else parts
    ext = Path(resolved_parts[-1]).suffix.lower()
    if ext not in ALLOWED_TARGET_EXTENSIONS:
        raise ValueError(f"disallowed report target extension {ext!r}: {rel_href!r}")
    return resolved_parts, "/".join(resolved_parts)


def _verify_target_at_fd(
    root_fd: int,
    rel_href: str,
    aliases: Mapping[str, str],
) -> tuple[os.stat_result, str]:
    resolved_parts, resolved_rel = _resolve_target_parts(rel_href, aliases)
    try:
        st, _ = _read_rel_file_at_fd(root_fd, resolved_parts, max_bytes=0)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"missing target report file inside reports_dir: {rel_href}") from exc
    return st, resolved_rel


def _ensure_out_dir_nofollow(raw_dir: str | Path) -> tuple[Path, int, os.stat_result]:
    try:
        return _open_dir_nofollow(raw_dir)
    except FileNotFoundError:
        raw_s = "" if raw_dir is None else str(raw_dir)
        if not raw_s.strip() or "\\" in raw_s or "\x00" in raw_s or any(ord(c) < 32 or ord(c) == 127 for c in raw_s):
            raise ValueError(f"invalid directory path: {raw_dir!r}") from None
        p = Path(raw_s).expanduser()
        if ".." in p.parts:
            raise ValueError(f"unsafe parent traversal '..' forbidden: {raw_dir!r}") from None
        if not p.is_absolute():
            p = Path.cwd() / p
        if ".." in p.parts or not _is_safe_segment(p.name):
            raise ValueError(f"invalid output directory path: {raw_dir!r}") from None
        _, parent_fd, _ = _open_dir_nofollow(p.parent)
        try:
            try:
                os.mkdir(p.name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        finally:
            os.close(parent_fd)
        return _open_dir_nofollow(p)


def _preflight_portal_output_at_fd(
    dir_fd: int,
    dir_path: Path,
    leaf_name: str,
    *,
    force: bool,
) -> int | None:
    if not _is_safe_segment(leaf_name) or Path(leaf_name).suffix.lower() not in (".html", ".htm"):
        raise ValueError(f"unsafe portal output filename: {leaf_name!r}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    dst_path = dir_path / leaf_name
    try:
        lst = os.lstat(leaf_name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"symlink or non-regular file forbidden at output path: {dst_path}")
    if os.geteuid() != 0 and lst.st_uid not in (os.geteuid(), 0):
        raise PermissionError(f"foreign file ownership forbidden at output path: {dst_path}")
    existing_mode = (lst.st_mode & 0o644) or 0o600
    if not force:
        efd = os.open(leaf_name, os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=dir_fd)
        try:
            os.set_blocking(efd, True)
            raw_existing = os.read(efd, 8192)
        finally:
            os.close(efd)
        head_txt = raw_existing.decode("utf-8", errors="replace")
        if PORTAL_GENERATED_MARKER not in head_txt:
            raise FileExistsError(
                f"refusing to overwrite existing non-MedCare HTML without --force: {dst_path}"
            )
    return existing_mode


def _atomic_write_portal_html_at_fd(
    dir_fd: int,
    dir_path: Path,
    dir_st: os.stat_result,
    leaf_name: str,
    html_text: str,
    *,
    force: bool,
) -> Path:
    if PORTAL_GENERATED_MARKER not in html_text:
        raise RuntimeError("internal error: portal HTML missing generated marker")
    existing_mode = _preflight_portal_output_at_fd(dir_fd, dir_path, leaf_name, force=force)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    dst_path = dir_path / leaf_name

    if existing_mode is not None:
        file_mode = existing_mode
    elif (dir_st.st_mode & 0o077) == 0:
        file_mode = 0o600
    elif (dir_st.st_mode & 0o007) == 0:
        file_mode = 0o640
    else:
        file_mode = 0o644

    payload = html_text.encode("utf-8")
    tmp_name = f".{leaf_name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, file_mode, dir_fd=dir_fd)
    try:
        os.fchmod(tfd, file_mode)
        if os.geteuid() == 0 and dir_st.st_uid != 0:
            os.fchown(tfd, dir_st.st_uid, dir_st.st_gid)
        mv = memoryview(payload)
        while mv:
            n = os.write(tfd, mv)
            mv = mv[n:]
        os.fsync(tfd)
        os.close(tfd)
        tfd = -1
        os.replace(tmp_name, leaf_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
        return dst_path
    except BaseException:
        if tfd >= 0:
            os.close(tfd)
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        raise


def _prune_stale_portal_html_at_fd(dir_fd: int, keep_leaves: set[str]) -> None:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    scan_fd = os.open(".", os.O_RDONLY | o_dir | o_nofollow, dir_fd=dir_fd)
    try:
        with os.scandir(scan_fd) as it:
            entries = [e.name for e in it if not e.is_symlink() and e.is_file(follow_symlinks=False)]
    finally:
        os.close(scan_fd)
    for name in entries:
        if name in keep_leaves or not _is_safe_segment(name) or Path(name).suffix.lower() not in (".html", ".htm"):
            continue
        try:
            _, head_bytes = _read_rel_file_at_fd(dir_fd, [name], max_bytes=8192)
        except (OSError, ValueError):
            continue
        head_txt = head_bytes.decode("utf-8", errors="replace")
        if PORTAL_GENERATED_MARKER in head_txt and not has_clinical_deliverable_markers(head_bytes):
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass


class _TitleMetaExtractor(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_parts: list[str] = []
        self.track_role: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t == "meta":
            ad = {k.lower(): (v or "").strip() for k, v in attrs}
            if ad.get("name", "").lower() == "medcare-track" and ad.get("content"):
                self.track_role = ad["content"].lower()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)

    @property
    def title(self) -> str:
        raw = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
        return raw.replace(" · ", " — ")


def _humanize_stem(stem: str) -> str:
    cleaned = _LEAD_SEQ_RE.sub("", stem)
    cleaned = cleaned.replace("_", " ").replace("-", " ").strip()
    return re.sub(r"\s+", " ", cleaned) or stem


def _extract_date(rel_path: str, mtime: float) -> str:
    m_iso = _DATE_ISO_RE.search(rel_path)
    if m_iso:
        return m_iso.group(1)
    m_cmp = _DATE_COMPACT_RE.search(rel_path)
    if m_cmp:
        return f"{m_cmp.group(1)}-{m_cmp.group(2)}-{m_cmp.group(3)}"
    return datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d")


def _classify_deliverable(rel_path: str, title: str, ext: str, track_role: str) -> tuple[str, str, str]:
    low = f"{rel_path} {title}".lower()
    if ext == ".ics":
        return "clinician", "随访日历", "围术期或门诊复查日程提醒文件（可导入手机日历）。"
    if track_role == "family_guide" or any(
        k in low for k in ("family", "家属", "白话", "照护", "陪护", "居家", "大字版", "care-pack", "care_card")
    ):
        return "family", "家属与照护", "面向患者与家属的通俗病情梳理、用药核对提醒与居家陪护要点。"
    if any(k in low for k in ("tool", "model", "pack", "tracker", "记录器", "模型", "工具")):
        return "tool", "模型与工具", "本地辅助记录工具或模型包运行结果归档。"
    if any(
        k in low
        for k in ("card", "cards", "visit", "clinic", "看诊卡", "门诊", "沟通", "问诊", "话术", "请示", "script", "route")
    ) and track_role != "clinician_mdt":
        return "clinician", "门诊与沟通", "聚焦门诊短时间高效沟通的核心病史摘要与当面请示问题。"
    if track_role == "clinician_mdt" or any(
        k in low for k in ("mdt", "clinician", "expert", "review", "多学科", "专家", "定量", "影像", "3d", "mesh", "围术期")
    ):
        return "expert", "专家与影像", "客观检验时序、影像定量测量与待主诊医师复核事项汇编。"
    if ext == ".pdf":
        return "expert", "PDF 报告", "可直接转发或打印审阅的 PDF 版医疗报告。"
    return "expert", "归档报告", "本地离线归档的脱敏医疗报告文档。"


def _scan_discoverable_files(
    root_fd: int,
    *,
    excluded_root_names: set[str],
) -> list[dict[str, Any]]:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    discovered: list[dict[str, Any]] = []

    def _walk_dir(cur_fd: int, prefix_parts: list[str], depth: int) -> None:
        if depth > 2:
            return
        scan_fd = os.open(".", os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
        try:
            with os.scandir(scan_fd) as it:
                entries = sorted(it, key=lambda e: e.name)
        finally:
            os.close(scan_fd)

        for ent in entries:
            name = ent.name
            if not _is_safe_segment(name):
                continue
            try:
                if ent.is_symlink():
                    continue
                is_dir = ent.is_dir(follow_symlinks=False)
                is_reg = ent.is_file(follow_symlinks=False)
            except OSError:
                continue

            if not prefix_parts and name in excluded_root_names:
                continue

            if is_dir:
                if name.lower() in SKIP_SUBDIRS:
                    continue
                try:
                    sub_fd = os.open(name, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
                except OSError:
                    continue
                try:
                    if stat.S_ISDIR(os.fstat(sub_fd).st_mode):
                        _walk_dir(sub_fd, prefix_parts + [name], depth + 1)
                finally:
                    os.close(sub_fd)
                continue

            if not is_reg:
                continue
            ext = Path(name).suffix.lower()
            if ext not in DELIVERABLE_EXTENSIONS:
                continue
            rel_parts = prefix_parts + [name]
            read_cap = 65536 if ext in (".html", ".htm") else 0
            try:
                st, head_bytes = _read_rel_file_at_fd(root_fd, rel_parts, max_bytes=read_cap)
            except OSError:
                continue

            title = ""
            track_role = ""
            if ext in (".html", ".htm"):
                head_txt = head_bytes[:65536].decode("utf-8", errors="replace")
                if PORTAL_GENERATED_MARKER in head_txt and not has_clinical_deliverable_markers(head_bytes):
                    continue
                parser = _TitleMetaExtractor()
                try:
                    parser.feed(head_txt)
                except Exception:
                    pass
                title = parser.title
                track_role = parser.track_role

            rel_str = "/".join(rel_parts)
            discovered.append(
                {
                    "rel": rel_str,
                    "parts": rel_parts,
                    "name": name,
                    "stem": Path(name).stem,
                    "ext": ext,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "inode": (int(st.st_dev), int(st.st_ino)),
                    "date": _extract_date(rel_str, st.st_mtime),
                    "raw_title": title,
                    "track_role": track_role,
                }
            )

    _walk_dir(root_fd, [], 0)
    return discovered


def _assign_case_slugs(files: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    has_root_deliverables = any(len(f["parts"]) == 1 for f in files)
    root_word_prefixes: set[str] = set()
    for f in files:
        if len(f["parts"]) == 1:
            stem = f["stem"]
            if _CASE_EXPLICIT_RE.match(stem) or _SLUG_NUM_PREFIX_RE.match(stem):
                continue
            mw = _SLUG_WORD_PREFIX_RE.match(stem)
            if mw:
                cand = mw.group(1).lower()
                if cand not in _GENERIC_REPORT_PREFIXES:
                    root_word_prefixes.add(cand)
    use_word_prefixes = len(root_word_prefixes) >= 2

    grouped: dict[str, list[dict[str, Any]]] = {}
    for f in files:
        parts = f["parts"]
        slug = "default"
        if len(parts) >= 2:
            top = parts[0].lower()
            if top == "cards" and has_root_deliverables:
                slug = "default"
            elif _SAFE_SLUG_RE.fullmatch(top):
                slug = top
        else:
            stem = f["stem"]
            m_exp = _CASE_EXPLICIT_RE.match(stem)
            m_num = _SLUG_NUM_PREFIX_RE.match(stem)
            m_wrd = _SLUG_WORD_PREFIX_RE.match(stem)
            if m_exp:
                cand = m_exp.group(1).lower()
                if _SAFE_SLUG_RE.fullmatch(cand):
                    slug = cand
            elif m_num and m_num.group(1).lower() not in _GENERIC_REPORT_PREFIXES:
                slug = m_num.group(1).lower()
            elif use_word_prefixes and m_wrd and m_wrd.group(1).lower() in root_word_prefixes:
                slug = m_wrd.group(1).lower()
        grouped.setdefault(slug, []).append(f)
    return grouped


def _pair_case_companions(raw_files: list[dict[str, Any]], case_slug: str) -> list[dict[str, Any]]:
    by_dir_stem_html: dict[tuple[str, str], dict[str, Any]] = {}
    for f in raw_files:
        if f["ext"] in (".html", ".htm"):
            d_prefix = "/".join(f["parts"][:-1])
            by_dir_stem_html[(d_prefix, f["stem"].lower())] = f

    companion_rels: set[str] = set()
    pdf_for_html: dict[str, str] = {}
    extra_for_html: dict[str, list[dict[str, str]]] = {}

    for f in raw_files:
        d_prefix = "/".join(f["parts"][:-1])
        stem_low = f["stem"].lower()
        if f["ext"] in (".html", ".htm"):
            for suf in ("-pdf", "_pdf", "-print", "_print"):
                if stem_low.endswith(suf):
                    base_stem = stem_low[: -len(suf)]
                    base_html = by_dir_stem_html.get((d_prefix, base_stem))
                    if base_html and base_html["rel"] != f["rel"]:
                        companion_rels.add(f["rel"])
                        pdf_for_html.setdefault(base_html["rel"], f["rel"])
                    break

    for f in raw_files:
        if f["ext"] != ".pdf":
            continue
        d_prefix = "/".join(f["parts"][:-1])
        stem_low = f["stem"].lower()
        candidates = [stem_low]
        for suf in ("-pdf", "_pdf", "-print", "_print"):
            if stem_low.endswith(suf):
                candidates.append(stem_low[: -len(suf)])
        matched_html = None
        for c_stem in candidates:
            if (d_prefix, c_stem) in by_dir_stem_html:
                cand_h = by_dir_stem_html[(d_prefix, c_stem)]
                if cand_h["rel"] not in companion_rels:
                    matched_html = cand_h
                    break
        if matched_html is not None:
            companion_rels.add(f["rel"])
            prev_comp = pdf_for_html.get(matched_html["rel"])
            if prev_comp and prev_comp.endswith((".html", ".htm")):
                extra_for_html.setdefault(matched_html["rel"], []).append(
                    {"label": "打印版网页", "href": prev_comp, "kind": "open"}
                )
            pdf_for_html[matched_html["rel"]] = f["rel"]

    items: list[dict[str, Any]] = []
    for f in raw_files:
        if f["rel"] in companion_rels:
            continue
        stem_clean = f["stem"]
        if case_slug != "default" and stem_clean.lower().startswith(case_slug + "-"):
            stem_clean = stem_clean[len(case_slug) + 1 :]
        elif case_slug != "default" and stem_clean.lower().startswith(case_slug + "_"):
            stem_clean = stem_clean[len(case_slug) + 1 :]
        title = f["raw_title"] or _humanize_stem(stem_clean)
        cat, tier_tag, desc = _classify_deliverable(f["rel"], title, f["ext"], f["track_role"])
        items.append(
            {
                "href": f["rel"],
                "title": title,
                "date": f["date"],
                "mtime": f["mtime"],
                "size": f["size"],
                "category": cat,
                "tier_tag": tier_tag,
                "desc": desc,
                "pdf_href": pdf_for_html.get(f["rel"], ""),
                "extras": extra_for_html.get(f["rel"], []),
            }
        )

    items.sort(key=lambda x: (x["date"], x["mtime"], x["href"]), reverse=True)
    return items


def _promote_three_tiers(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return []
    used_hrefs: set[str] = set()

    def _pick(target_cat: str) -> dict[str, Any] | None:
        for it in items:
            if it["href"] not in used_hrefs and it["category"] == target_cat:
                used_hrefs.add(it["href"])
                return it
        return None

    def _pick_any() -> dict[str, Any] | None:
        for it in items:
            if it["href"] not in used_hrefs:
                used_hrefs.add(it["href"])
                return it
        return None

    t1_match = _pick("family")
    t2_match = _pick("clinician")
    t3_match = _pick("expert")

    specs = [
        (
            1,
            "T1",
            t1_match,
            "家属白话与照护",
            "患者与家属阅读",
            "通俗梳理当前已核实情况、用药核对事项与居家陪护观察重点。",
            "最新报告直达（待补家属版）",
            "通用归档回退",
            "未检出独立家属版",
            "当前目录暂未单列独立家属白话版，已回退指向现有归档报告。",
        ),
        (
            2,
            "T2",
            t2_match,
            "门诊 5 分钟沟通",
            "门诊面诊快速沟通",
            "聚焦门诊核心病程时间线与当面请示主诊医师的关键问题。",
            "门诊沟通参考（归档回退）",
            "门诊沟通回退",
            "未检出独立看诊卡",
            "当前目录暂未单列独立看诊卡，面诊时可直接打开该归档报告辅助沟通。",
        ),
        (
            3,
            "T3",
            t3_match,
            "多学科专家深读",
            "主诊与多学科医师参考",
            "客观检验趋势、三维影像测量参数与待主诊医师复核事项汇编。",
            "医师复核参考（归档回退）",
            "医师复核回退",
            "未检出独立专家版",
            "当前目录暂未单列独立专家简报，可审阅当前归档报告核对客观记录。",
        ),
    ]

    tiers: list[dict[str, Any]] = []
    for num, code, matched, ok_lbl, ok_aud, ok_note, fb_lbl, fb_aud, fb_status, fb_note in specs:
        if matched is not None:
            tiers.append(
                {
                    "tier": num,
                    "tier_code": code,
                    "tier_label": ok_lbl,
                    "audience": ok_aud,
                    "status_note": "当期最新",
                    "date": matched["date"],
                    "title": matched["title"],
                    "note": ok_note,
                    "primary_href": matched["href"],
                    "primary_label": "打开报告",
                    "pdf_href": matched.get("pdf_href", ""),
                    "extras": list(matched.get("extras", [])),
                }
            )
        else:
            alt = _pick_any()
            chosen = alt if alt is not None else items[0]
            tiers.append(
                {
                    "tier": num,
                    "tier_code": code,
                    "tier_label": fb_lbl,
                    "audience": fb_aud,
                    "status_note": fb_status,
                    "date": chosen["date"],
                    "title": chosen["title"],
                    "note": fb_note,
                    "primary_href": chosen["href"],
                    "primary_label": "打开报告",
                    "pdf_href": chosen.get("pdf_href", ""),
                    "extras": list(chosen.get("extras", [])),
                }
            )
    return tiers


def _build_stages_from_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_month: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        ym = it["date"][:7] if len(it["date"]) >= 7 else "未知日期"
        by_month.setdefault(ym, []).append(it)
    months = sorted(by_month.keys(), reverse=True)
    if len(months) <= 1:
        dates = [it["date"] for it in items]
        period = dates[0] if len(set(dates)) == 1 else f"{min(dates)} 至 {max(dates)}"
        return [
            {
                "stage_title": "当期归档报告",
                "period": period,
                "default_open": True,
                "items": items,
            }
        ]
    stages: list[dict[str, Any]] = []
    for idx, ym in enumerate(months):
        grp = by_month[ym]
        dates = [it["date"] for it in grp]
        period = dates[0] if len(set(dates)) == 1 else f"{min(dates)} 至 {max(dates)}"
        stages.append(
            {
                "stage_title": f"{ym} 阶段归档（当期）" if idx == 0 else f"{ym} 历史归档",
                "period": period,
                "default_open": idx == 0,
                "items": grp,
            }
        )
    return stages


def _format_case_display_name(slug: str) -> str:
    if slug == "default":
        return "默认病例归档"
    pretty = slug.replace("_", "-").upper() if slug.startswith("case") else slug.replace("_", "-")
    return f"病例 {pretty}"


def _derive_case_tokens(slug: str, cid: str) -> tuple[frozenset[str], frozenset[str]]:
    base = {slug.lower(), cid.lower()}
    shorts: set[str] = set()
    for tok in (slug.lower(), cid.lower()):
        rest = ""
        if tok.startswith(("case-", "case_")):
            rest = tok[5:]
        elif tok.startswith("case") and len(tok) > 4 and tok[4:].isalnum():
            rest = tok[4:]
        if rest and len(rest) >= 2 and _SAFE_SLUG_RE.fullmatch(rest) and rest not in _GENERIC_REPORT_PREFIXES:
            shorts.add(rest)
    merged = frozenset(base | shorts)
    return merged, merged


def _path_matches_case_tokens(
    rel_path: str,
    dir_tokens: frozenset[str],
    prefix_tokens: frozenset[str],
) -> bool:
    parts = rel_path.split("/")
    if len(parts) >= 2:
        return parts[0].lower() in dir_tokens
    stem_low = Path(parts[0]).stem.lower()
    return any(
        stem_low == tok or stem_low.startswith(tok + "-") or stem_low.startswith(tok + "_")
        for tok in prefix_tokens
    )


def _extract_explicit_case_token_from_rel(rel_path: str) -> str:
    parts = rel_path.split("/")
    if len(parts) >= 2:
        top = parts[0].lower()
        if re.fullmatch(r"case[-_]?[a-z0-9]+", top):
            return top
    m = _CASE_EXPLICIT_RE.match(Path(parts[-1]).stem)
    if m:
        return m.group(1).lower()
    return ""


def _iter_case_hrefs(case: Mapping[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for t_idx, t in enumerate(case.get("tiers") or ()):
        p_href = str(t.get("primary_href") or "").strip()
        if p_href:
            pairs.append((f"tier[{t_idx}].primary_href", p_href))
        pdf_h = str(t.get("pdf_href") or "").strip()
        if pdf_h:
            pairs.append((f"tier[{t_idx}].pdf_href", pdf_h))
        for ex_idx, ex in enumerate(t.get("extras") or ()):
            ex_h = str(ex.get("href") or "").strip()
            if ex_h:
                pairs.append((f"tier[{t_idx}].extras[{ex_idx}].href", ex_h))
    for s_idx, st in enumerate(case.get("stages") or ()):
        for i_idx, it in enumerate(st.get("items") or ()):
            it_h = str(it.get("href") or "").strip()
            if it_h:
                pairs.append((f"stage[{s_idx}].items[{i_idx}].href", it_h))
            it_pdf = str(it.get("pdf_href") or "").strip()
            if it_pdf:
                pairs.append((f"stage[{s_idx}].items[{i_idx}].pdf_href", it_pdf))
            for ex_idx, ex in enumerate(it.get("extras") or ()):
                ex_h = str(ex.get("href") or "").strip()
                if ex_h:
                    pairs.append((f"stage[{s_idx}].items[{i_idx}].extras[{ex_idx}].href", ex_h))
    return pairs


def _assert_case_links_owned(
    case: Mapping[str, Any],
    *,
    aliases: Mapping[str, str],
    root_fd: int | None = None,
    forbidden_other_files: frozenset[str] = frozenset(),
    forbidden_other_inodes: frozenset[tuple[int, int]] = frozenset(),
    require_trusted_inventory: bool = True,
) -> None:
    slug = str(case.get("slug") or case.get("id") or "<unknown>")
    href_pairs = _iter_case_hrefs(case)
    raw_trusted = case.get("trusted_files")
    if raw_trusted is None:
        if require_trusted_inventory and href_pairs:
            raise ValueError(f"case {slug!r} missing validated per-case trusted_files inventory")
        trusted_set: set[str] = set()
    else:
        trusted_set = {str(x) for x in raw_trusted}
        if require_trusted_inventory and href_pairs and not trusted_set:
            raise ValueError(f"case {slug!r} has empty trusted_files inventory")

    raw_inodes = case.get("trusted_inodes")
    if raw_inodes is not None:
        trusted_inode_set: set[tuple[int, int]] = {(int(pair[0]), int(pair[1])) for pair in raw_inodes}
        inode_overlap = trusted_inode_set & forbidden_other_inodes
        if inode_overlap:
            raise ValueError(
                f"case {slug!r} trusted_inodes inventory collides with another case on file identity "
                f"{sorted(inode_overlap)[0]!r}"
            )
    else:
        trusted_inode_set = set()
        if root_fd is not None and require_trusted_inventory and href_pairs:
            raise ValueError(f"case {slug!r} missing validated per-case trusted_inodes inventory")

    if root_fd is not None and require_trusted_inventory and href_pairs and not trusted_inode_set:
        raise ValueError(f"case {slug!r} has empty trusted_inodes inventory")

    for field_lbl, raw_href in href_pairs:
        if root_fd is not None:
            st, resolved_rel = _verify_target_at_fd(root_fd, raw_href, aliases)
            ino_key = (int(st.st_dev), int(st.st_ino))
        else:
            _, resolved_rel = _resolve_target_parts(raw_href, aliases)
            ino_key = None
        if require_trusted_inventory and resolved_rel not in trusted_set:
            raise ValueError(
                f"case {slug!r} link {field_lbl}={raw_href!r} (resolved {resolved_rel!r}) "
                "is outside this case's trusted report inventory"
            )
        if resolved_rel in forbidden_other_files:
            raise ValueError(
                f"case {slug!r} link {field_lbl}={raw_href!r} (resolved {resolved_rel!r}) "
                "belongs to another case's report inventory"
            )
        if ino_key is not None:
            if require_trusted_inventory and ino_key not in trusted_inode_set:
                raise ValueError(
                    f"case {slug!r} link {field_lbl}={raw_href!r} (resolved {resolved_rel!r}, inode={ino_key}) "
                    "is outside this case's trusted inode inventory"
                )
            if ino_key in forbidden_other_inodes:
                raise ValueError(
                    f"case {slug!r} link {field_lbl}={raw_href!r} (resolved {resolved_rel!r}, inode={ino_key}) "
                    "shares file identity with another case's report inventory"
                )


def _has_numbered_report_prefix(name: str) -> bool:
    return len(name) >= 3 and name[:2].isdigit() and name[2] == "-"


def _collect_root_collision_state(
    root_fd: int,
    *,
    separate_out_dir: bool,
    aliases: Mapping[str, str],
) -> tuple[set[str], set[str]]:
    reserved_names: set[str] = {"index.html"} | set(aliases.keys())
    numbered_prefixes: set[str] = set()
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    scan_fd = os.open(".", os.O_RDONLY | o_dir | o_nofollow, dir_fd=root_fd)
    try:
        with os.scandir(scan_fd) as it:
            entries = sorted(it, key=lambda e: e.name)
    finally:
        os.close(scan_fd)

    for ent in entries:
        name = ent.name
        try:
            is_sym = ent.is_symlink()
            is_reg = (not is_sym) and ent.is_file(follow_symlinks=False)
        except OSError:
            is_sym = False
            is_reg = False

        is_generated_portal = False
        if is_reg and _is_safe_segment(name) and Path(name).suffix.lower() in (".html", ".htm"):
            try:
                _, head_bytes = _read_rel_file_at_fd(root_fd, [name], max_bytes=65536)
            except (OSError, ValueError):
                head_bytes = b""
            head_txt = head_bytes.decode("utf-8", errors="replace")
            if PORTAL_GENERATED_MARKER in head_txt and not has_clinical_deliverable_markers(head_bytes):
                is_generated_portal = True

        if separate_out_dir or not is_generated_portal:
            reserved_names.add(name)

        if (
            is_reg
            and not is_generated_portal
            and not name.startswith(".")
            and Path(name).suffix.lower() in ALLOWED_TARGET_EXTENSIONS
            and _has_numbered_report_prefix(name)
        ):
            numbered_prefixes.add(name[:3])

    return reserved_names, numbered_prefixes


def _allocate_standalone_filename(
    slug: str,
    *,
    output_leaf: str,
    reserved_names: set[str],
    seen_standalones: set[str],
    peer_default_names: set[str] | frozenset[str] = frozenset(),
) -> str:
    blocked_low = {"index.html"} | ({output_leaf.lower()} if output_leaf else set())
    blocked_low.update(n.lower() for n in reserved_names)
    blocked_low.update(n.lower() for n in seen_standalones)
    peer_low = {n.lower() for n in peer_default_names} - {f"{slug}.html".lower()}

    primary_cands = [f"{slug}.html"]
    if not slug.startswith("case-"):
        primary_cands.append(f"case-{slug}.html")
    primary_cands.append(f"{slug}-portal.html")
    primary_cands.append(f"portal-{slug}.html")

    def _usable(cand: str) -> bool:
        cl = cand.lower()
        return (
            _is_safe_segment(cand)
            and cl.endswith(".html")
            and not _has_numbered_report_prefix(cand)
            and cl not in blocked_low
            and cl not in peer_low
        )

    for cand in primary_cands:
        if _usable(cand):
            return cand
    idx = 2
    while True:
        cand = f"portal-{slug}-{idx}.html"
        if _usable(cand):
            return cand
        idx += 1


def _discover_portal_model(
    root_fd: int,
    *,
    output_leaf: str,
    standalone_enabled: bool,
    reserved_root_names: set[str],
    title_override: str = "",
    subtitle_override: str = "",
) -> dict[str, Any]:
    excluded_scan_names = {"index.html"}
    if output_leaf:
        excluded_scan_names.add(output_leaf)
    discovered = _scan_discoverable_files(root_fd, excluded_root_names=excluded_scan_names)
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    if not discovered:
        return {
            "portal_title": title_override or "MedCare 医疗报告门户",
            "portal_subtitle": subtitle_override or "按阅读对象分层直达，完整历史报告时间轴归档",
            "updated_at": today,
            "cases": [],
        }

    grouped = _assign_case_slugs(discovered)
    ordered_slugs = sorted(grouped.keys(), key=lambda s: (0 if s != "default" else 1, s))

    owner_by_inode: dict[tuple[int, int], tuple[str, str]] = {}
    for slug in ordered_slugs:
        for f in grouped[slug]:
            ino_key = (int(f["inode"][0]), int(f["inode"][1]))
            prev_owner = owner_by_inode.get(ino_key)
            if prev_owner is not None and prev_owner[0] != slug:
                raise ValueError(
                    f"cross-case report inode conflict in auto-discovery: {f['rel']!r} in case {slug!r} "
                    f"aliases/hardlinks {prev_owner[1]!r} owned by case {prev_owner[0]!r} (inode={ino_key})"
                )
            owner_by_inode[ino_key] = (slug, f["rel"])

    discovered_root_rels = {d["rel"] for d in discovered if len(d["parts"]) == 1}
    effective_reserved = reserved_root_names | discovered_root_rels
    peer_default_names = {
        f"{s}.html"
        for s in ordered_slugs
        if s != "default" and not _has_numbered_report_prefix(f"{s}.html")
    }
    seen_standalones: set[str] = set()

    cases: list[dict[str, Any]] = []
    all_dates: list[str] = []
    for slug in ordered_slugs:
        group_files = grouped[slug]
        trusted_files = tuple(sorted({f["rel"] for f in group_files}))
        trusted_inodes = tuple(sorted({(int(f["inode"][0]), int(f["inode"][1])) for f in group_files}))
        items = _pair_case_companions(group_files, slug)
        if not items:
            continue
        latest_date = max(it["date"] for it in items)
        all_dates.append(latest_date)
        tiers = _promote_three_tiers(items)
        stages = _build_stages_from_items(items)

        standalone_file = ""
        if standalone_enabled and slug != "default":
            standalone_file = _allocate_standalone_filename(
                slug,
                output_leaf=output_leaf,
                reserved_names=effective_reserved,
                seen_standalones=seen_standalones,
                peer_default_names=peer_default_names,
            )
            seen_standalones.add(standalone_file)

        pdf_count = sum(1 for it in items if it.get("pdf_href") or it["href"].lower().endswith(".pdf"))
        badge = f"含 {pdf_count} 份 PDF 伴侣" if pdf_count else "本地离线归档"
        case_obj = {
            "id": slug,
            "slug": slug,
            "is_patient": True,
            "name": _format_case_display_name(slug),
            "badge": badge,
            "short_status": f"共 {len(items)} 份报告",
            "summary": "系统已自动按阅读对象提取三层快捷入口，并合并网页版与配套 PDF 文件。",
            "latest_date": latest_date,
            "standalone_file": standalone_file,
            "trusted_files": trusted_files,
            "trusted_inodes": trusted_inodes,
            "tiers": tiers,
            "stages": stages,
        }
        _assert_case_links_owned(case_obj, aliases={}, root_fd=root_fd, require_trusted_inventory=True)
        cases.append(case_obj)

    cases.sort(key=lambda c: (c["latest_date"], c["slug"]), reverse=True)
    updated_at = max(all_dates) if all_dates else today
    default_sub = (
        f"共收录 {len(cases)} 个独立病例归档，支持跨病例检索与单病例独立页分享"
        if len(cases) > 1
        else "按阅读对象分层直达，完整历史报告时间轴归档"
    )
    return {
        "portal_title": title_override or "MedCare 医疗报告门户",
        "portal_subtitle": subtitle_override or default_sub,
        "updated_at": updated_at,
        "cases": cases,
    }


def _normalize_extras(
    raw_extras: Any,
    *,
    claim_fn: Any,
    field_prefix: str,
) -> list[dict[str, str]]:
    if raw_extras is None:
        return []
    if not isinstance(raw_extras, list):
        raise ValueError("manifest 'extras' must be a list")
    out: list[dict[str, str]] = []
    for idx, ex in enumerate(raw_extras):
        if not isinstance(ex, dict):
            raise ValueError("manifest extra entry must be an object")
        label = str(ex.get("label") or "").strip()
        href = str(ex.get("href") or "").strip()
        if not label or not href:
            raise ValueError("manifest extra entry requires non-empty 'label' and 'href'")
        claim_fn(href, f"{field_prefix}.extras[{idx}].href")
        out.append({"label": label, "href": href, "kind": str(ex.get("kind") or "open").strip()})
    return out


def _normalize_prefix_spec(raw_prefix: Any, *, slug: str) -> tuple[str, ...]:
    if raw_prefix is None:
        return ()
    raw_list = [raw_prefix] if isinstance(raw_prefix, str) else raw_prefix
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError(f"manifest case {slug!r} 'prefix'/'file_prefixes' must be a non-empty string or list")
    cleaned: list[str] = []
    for item in raw_list:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"manifest case {slug!r} contains empty file prefix")
        p = item.strip().lower()
        if p.startswith("/") or "\\" in p or "\x00" in p or ".." in p.split("/"):
            raise ValueError(f"unsafe file prefix {item!r} in case {slug!r}")
        cleaned.append(p)
    return tuple(cleaned)


def _load_validated_manifest_model(
    raw_manifest: Any,
    *,
    root_fd: int,
    aliases: Mapping[str, str],
    output_leaf: str,
    standalone_enabled: bool,
    reserved_root_names: set[str],
    root_numbered_prefixes: set[str],
    title_override: str = "",
    subtitle_override: str = "",
) -> dict[str, Any]:
    if not isinstance(raw_manifest, dict):
        raise ValueError("portal manifest must be a JSON object")
    if "schema_version" in raw_manifest:
        sv = raw_manifest["schema_version"]
        if isinstance(sv, bool) or sv not in SUPPORTED_MANIFEST_VERSIONS:
            raise ValueError(
                f"unsupported manifest schema_version {sv!r}; expected {SUPPORTED_MANIFEST_VERSIONS}"
            )
    raw_cases = raw_manifest.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("portal manifest requires a non-empty 'cases' list")

    default_tier_meta = {
        1: ("T1", "家属白话与照护", "患者与家属阅读"),
        2: ("T2", "门诊 5 分钟沟通", "门诊面诊快速沟通"),
        3: ("T3", "多学科专家深读", "主诊与多学科医师参考"),
    }

    reserved_low = {n.lower() for n in reserved_root_names} | set(k.lower() for k in aliases)
    portal_out_low = {"index.html"} | ({output_leaf.lower()} if output_leaf else set())
    peer_default_names: set[str] = set()
    peer_explicit_by_idx: dict[int, str] = {}
    for idx_pre, rc_pre in enumerate(raw_cases):
        if isinstance(rc_pre, dict):
            s_pre = str(rc_pre.get("slug") or rc_pre.get("id") or "").strip().lower()
            raw_sf_pre = rc_pre.get("standalone_file")
            if isinstance(raw_sf_pre, str) and raw_sf_pre.strip():
                peer_explicit_by_idx[idx_pre] = raw_sf_pre.strip()
            elif (
                ("standalone_file" not in rc_pre or raw_sf_pre == "")
                and rc_pre.get("is_patient") is not False
                and _SAFE_SLUG_RE.fullmatch(s_pre)
                and not _has_numbered_report_prefix(f"{s_pre}.html")
            ):
                peer_default_names.add(f"{s_pre}.html")

    seen_ids: set[str] = set()
    seen_slugs: set[str] = set()
    seen_standalones: set[str] = set()
    seen_standalones_low: set[str] = set()
    case_specs: list[dict[str, Any]] = []

    for case_idx, rc in enumerate(raw_cases):
        if not isinstance(rc, dict):
            raise ValueError(f"manifest case[{case_idx}] must be an object")
        raw_slug = rc.get("slug") or rc.get("id")
        raw_id = rc.get("id") or rc.get("slug")
        slug = _validate_case_slug(str(raw_slug or ""))
        cid = _validate_case_slug(str(raw_id or ""))
        if cid in seen_ids or slug in seen_slugs:
            raise ValueError(f"duplicate case id/slug in manifest: {cid!r} / {slug!r}")
        seen_ids.add(cid)
        seen_slugs.add(slug)

        name = str(rc.get("name") or "").strip().replace(" · ", " — ")
        if not name:
            raise ValueError(f"manifest case {slug!r} requires non-empty 'name'")

        is_patient = True
        if "is_patient" in rc:
            if not isinstance(rc["is_patient"], bool):
                raise ValueError(f"manifest case {slug!r} 'is_patient' must be a boolean")
            is_patient = rc["is_patient"]

        raw_cdir = rc.get("case_dir") if "case_dir" in rc else rc.get("subdir")
        case_dir = ""
        if raw_cdir is not None:
            if not isinstance(raw_cdir, str) or not _is_safe_segment(raw_cdir.strip()):
                raise ValueError(f"invalid case_dir {raw_cdir!r} in case {slug!r}")
            case_dir = raw_cdir.strip()

        raw_pref = rc.get("file_prefixes") if "file_prefixes" in rc else rc.get("prefix")
        file_prefixes = _normalize_prefix_spec(raw_pref, slug=slug)

        explicit_allowed: set[str] | None = None
        explicit_allowed_raw_pairs: list[tuple[str, os.stat_result, str]] = []
        if "allowed_files" in rc and rc["allowed_files"] is not None:
            raw_af = rc["allowed_files"]
            if not isinstance(raw_af, list) or not raw_af:
                raise ValueError(f"manifest case {slug!r} 'allowed_files' must be a non-empty list")
            explicit_allowed = set()
            for af_idx, af_item in enumerate(raw_af):
                if not isinstance(af_item, str) or not af_item.strip():
                    raise ValueError(f"manifest case {slug!r} allowed_files[{af_idx}] must be a non-empty path")
                af_clean = af_item.strip()
                af_st, af_res = _verify_target_at_fd(root_fd, af_clean, aliases)
                explicit_allowed.add(af_res)
                explicit_allowed_raw_pairs.append((af_clean, af_st, af_res))

        sfile = ""
        if standalone_enabled:
            if "standalone_file" in rc and rc["standalone_file"] is None:
                sfile = ""
            elif not is_patient and "standalone_file" not in rc:
                sfile = ""
            elif "standalone_file" in rc and str(rc.get("standalone_file") or "").strip():
                if not isinstance(rc["standalone_file"], str):
                    raise ValueError(f"unsafe standalone_file {rc['standalone_file']!r} in case {slug!r}")
                raw_sf = rc["standalone_file"].strip()
                raw_sf_low = raw_sf.lower()
                if not _is_safe_segment(raw_sf) or Path(raw_sf).suffix.lower() != ".html":
                    raise ValueError(f"unsafe standalone_file {raw_sf!r} in case {slug!r}")
                if raw_sf_low in portal_out_low:
                    raise ValueError(f"standalone_file {raw_sf!r} collides with portal output {output_leaf!r}")
                if raw_sf_low in seen_standalones_low or raw_sf_low in (
                    {n.lower() for n in peer_default_names} - {f"{slug}.html".lower()}
                ):
                    raise ValueError(f"duplicate standalone_file {raw_sf!r} across cases")
                if raw_sf_low in reserved_low:
                    raise ValueError(
                        f"standalone_file {raw_sf!r} in case {slug!r} collides with existing report or alias"
                    )
                if _has_numbered_report_prefix(raw_sf) and raw_sf[:3] in root_numbered_prefixes:
                    raise ValueError(
                        f"standalone_file {raw_sf!r} in case {slug!r} collides with numbered report prefix {raw_sf[:3]!r}"
                    )
                seen_standalones.add(raw_sf)
                seen_standalones_low.add(raw_sf_low)
                sfile = raw_sf
            else:
                if "standalone_file" in rc and not isinstance(rc["standalone_file"], str):
                    raise ValueError(f"unsafe standalone_file {rc['standalone_file']!r} in case {slug!r}")
                other_explicit = {v for k, v in peer_explicit_by_idx.items() if k != case_idx}
                sfile = _allocate_standalone_filename(
                    slug,
                    output_leaf=output_leaf,
                    reserved_names=reserved_root_names,
                    seen_standalones=seen_standalones,
                    peer_default_names=peer_default_names | other_explicit,
                )
                seen_standalones.add(sfile)
                seen_standalones_low.add(sfile.lower())

        dir_tokens, prefix_tokens = _derive_case_tokens(slug, cid)
        if case_dir:
            dir_tokens = frozenset(set(dir_tokens) | {case_dir.lower()})
        case_specs.append(
            {
                "rc": rc,
                "cid": cid,
                "slug": slug,
                "name": name,
                "is_patient": is_patient,
                "case_dir": case_dir,
                "file_prefixes": file_prefixes,
                "explicit_allowed": explicit_allowed,
                "explicit_allowed_raw_pairs": explicit_allowed_raw_pairs,
                "standalone_file": sfile,
                "dir_tokens": dir_tokens,
                "prefix_tokens": prefix_tokens,
                "all_tokens": frozenset(set(dir_tokens) | set(prefix_tokens)),
                "trusted_files": set(),
                "trusted_inodes": set(),
            }
        )

    excluded_portal_names = ({"index.html"} | ({output_leaf} if output_leaf else set())) | seen_standalones
    disk_discovered = _scan_discoverable_files(root_fd, excluded_root_names=excluded_portal_names)
    raw_disk_grouped = _assign_case_slugs(disk_discovered)
    disk_grouped = {
        d_slug: {entry["rel"] for entry in entries}
        for d_slug, entries in raw_disk_grouped.items()
    }
    disk_grouped_inodes = {
        d_slug: {(int(entry["inode"][0]), int(entry["inode"][1])) for entry in entries}
        for d_slug, entries in raw_disk_grouped.items()
    }

    owner_by_resolved: dict[str, dict[str, Any]] = {}
    owner_by_inode: dict[tuple[int, int], tuple[dict[str, Any], str]] = {}
    owner_by_raw_href: dict[str, dict[str, Any]] = {}

    def _conflicts_across_cases(spec_a: Mapping[str, Any], spec_b: Mapping[str, Any]) -> bool:
        if spec_a["slug"] == spec_b["slug"]:
            return False
        return bool(
            spec_a["is_patient"]
            or spec_b["is_patient"]
            or spec_a["standalone_file"]
            or spec_b["standalone_file"]
        )

    def _check_not_foreign_case(
        cur_spec: Mapping[str, Any],
        raw_href: str,
        resolved_rel: str,
        field_label: str,
        *,
        st: os.stat_result | None = None,
    ) -> None:
        slug = cur_spec["slug"]
        for chk in (raw_href, resolved_rel):
            if chk in excluded_portal_names:
                raise ValueError(f"portal output HTML cannot be referenced as a case deliverable ({field_label}={raw_href!r})")
            exp_tok = _extract_explicit_case_token_from_rel(chk)
            if exp_tok and exp_tok not in cur_spec["all_tokens"]:
                raise ValueError(
                    f"cross-case target forbidden in case {slug!r}: {field_label}={raw_href!r} "
                    f"(resolved {resolved_rel!r}) belongs to {exp_tok!r}"
                )
            chk_low = chk.lower()
            chk_leaf_low = Path(chk).name.lower()
            for other in case_specs:
                if other["slug"] == slug:
                    continue
                if other["case_dir"] and (
                    chk_low == other["case_dir"].lower()
                    or chk_low.startswith(other["case_dir"].lower() + "/")
                ):
                    raise ValueError(
                        f"cross-case target forbidden in case {slug!r}: {field_label}={raw_href!r} "
                        f"enters case {other['slug']!r} directory {other['case_dir']!r}"
                    )
                if other["file_prefixes"] and any(
                    chk_low.startswith(pref) or chk_leaf_low.startswith(pref)
                    for pref in other["file_prefixes"]
                ):
                    raise ValueError(
                        f"cross-case target forbidden in case {slug!r}: {field_label}={raw_href!r} "
                        f"matches case {other['slug']!r} prefix"
                    )
                excl_dirs = other["dir_tokens"] - cur_spec["dir_tokens"]
                excl_prefs = other["prefix_tokens"] - cur_spec["prefix_tokens"]
                if _path_matches_case_tokens(chk, excl_dirs, excl_prefs):
                    raise ValueError(
                        f"cross-case target forbidden in case {slug!r}: {field_label}={raw_href!r} "
                        f"(resolved {resolved_rel!r}) matches case {other['slug']!r}"
                    )
        if cur_spec["explicit_allowed"] is None:
            ino_chk = (int(st.st_dev), int(st.st_ino)) if st is not None else None
            for d_slug, d_rels in disk_grouped.items():
                if d_slug != "default" and d_slug not in cur_spec["all_tokens"]:
                    if resolved_rel in d_rels or (ino_chk is not None and ino_chk in disk_grouped_inodes.get(d_slug, set())):
                        raise ValueError(
                            f"cross-case target forbidden in case {slug!r}: {field_label}={raw_href!r} "
                            f"(resolved {resolved_rel!r}) belongs to discovered case {d_slug!r}"
                        )

    def _register_ownership(
        cur_spec: dict[str, Any],
        raw_href: str,
        st: os.stat_result,
        resolved_rel: str,
        field_label: str,
    ) -> None:
        slug = cur_spec["slug"]
        prev_res = owner_by_resolved.get(resolved_rel)
        if prev_res is not None and _conflicts_across_cases(cur_spec, prev_res):
            raise ValueError(
                f"cross-case report ownership conflict: {field_label}={raw_href!r} "
                f"(resolved {resolved_rel!r}) in case {slug!r} is already owned by case {prev_res['slug']!r}"
            )
        ino_key = (int(st.st_dev), int(st.st_ino))
        prev_ino = owner_by_inode.get(ino_key)
        if prev_ino is not None and _conflicts_across_cases(cur_spec, prev_ino[0]):
            raise ValueError(
                f"cross-case report inode conflict: {field_label}={raw_href!r} "
                f"(resolved {resolved_rel!r}) in case {slug!r} aliases/hardlinks {prev_ino[1]!r} owned by case {prev_ino[0]['slug']!r}"
            )
        prev_raw = owner_by_raw_href.get(raw_href)
        if prev_raw is not None and _conflicts_across_cases(cur_spec, prev_raw):
            raise ValueError(
                f"cross-case href conflict: {field_label}={raw_href!r} in case {slug!r} "
                f"is already claimed by case {prev_raw['slug']!r}"
            )
        owner_by_resolved[resolved_rel] = cur_spec
        owner_by_inode[ino_key] = (cur_spec, resolved_rel)
        owner_by_raw_href[raw_href] = cur_spec
        cur_spec["trusted_files"].add(resolved_rel)
        cur_spec["trusted_inodes"].add(ino_key)

    for cspec in case_specs:
        for af_idx, (af_raw, af_st, af_res) in enumerate(cspec["explicit_allowed_raw_pairs"]):
            _check_not_foreign_case(cspec, af_raw, af_res, f"allowed_files[{af_idx}]", st=af_st)
            _register_ownership(cspec, af_raw, af_st, af_res, f"allowed_files[{af_idx}]")

    def _claim_case_target(cur_spec: dict[str, Any], raw_href: str, field_label: str) -> os.stat_result:
        slug = cur_spec["slug"]
        st, resolved_rel = _verify_target_at_fd(root_fd, raw_href, aliases)
        _check_not_foreign_case(cur_spec, raw_href, resolved_rel, field_label, st=st)

        if cur_spec["explicit_allowed"] is not None and resolved_rel not in cur_spec["explicit_allowed"]:
            raise ValueError(
                f"target {field_label}={raw_href!r} (resolved {resolved_rel!r}) "
                f"is outside case {slug!r} explicit allowed_files inventory"
            )
        if cur_spec["case_dir"]:
            cdir_low = cur_spec["case_dir"].lower()
            if not resolved_rel.lower().startswith(cdir_low + "/"):
                raise ValueError(
                    f"target {field_label}={raw_href!r} (resolved {resolved_rel!r}) "
                    f"must reside under case_dir {cur_spec['case_dir']!r} for case {slug!r}"
                )
        if cur_spec["file_prefixes"]:
            res_low = resolved_rel.lower()
            leaf_low = Path(resolved_rel).name.lower()
            if not any(res_low.startswith(p) or leaf_low.startswith(p) for p in cur_spec["file_prefixes"]):
                raise ValueError(
                    f"target {field_label}={raw_href!r} (resolved {resolved_rel!r}) "
                    f"does not match declared file_prefixes for case {slug!r}"
                )

        has_foreign_disk_cases = any(
            d_slug != "default" and d_slug not in cur_spec["all_tokens"]
            for d_slug in disk_grouped
        )
        if (
            cur_spec["explicit_allowed"] is None
            and not cur_spec["case_dir"]
            and not cur_spec["file_prefixes"]
            and (len(case_specs) > 1 or has_foreign_disk_cases)
            and (cur_spec["is_patient"] or cur_spec["standalone_file"])
        ):
            if not _path_matches_case_tokens(resolved_rel, cur_spec["dir_tokens"], cur_spec["prefix_tokens"]):
                raise ValueError(
                    f"target {field_label}={raw_href!r} (resolved {resolved_rel!r}) does not match case {slug!r} "
                    f"ownership boundary; place under '{slug}/', prefix with '{slug}-', or declare explicit 'allowed_files'"
                )

        _register_ownership(cur_spec, raw_href, st, resolved_rel, field_label)
        return st

    norm_cases: list[dict[str, Any]] = []
    all_dates: list[str] = []

    for cspec in case_specs:
        rc = cspec["rc"]
        slug = cspec["slug"]
        cid = cspec["cid"]
        name = cspec["name"]

        raw_stages = rc.get("stages")
        if not isinstance(raw_stages, list) or not raw_stages:
            raise ValueError(f"manifest case {slug!r} requires a non-empty 'stages' list")

        norm_stages: list[dict[str, Any]] = []
        case_dates: list[str] = []
        total_items = 0
        for st_idx, rst in enumerate(raw_stages):
            if not isinstance(rst, dict):
                raise ValueError(f"manifest case {slug!r} stage[{st_idx}] must be an object")
            st_title = str(rst.get("stage_title") or rst.get("title") or "").strip().replace(" · ", " — ")
            if not st_title:
                raise ValueError(f"manifest case {slug!r} stage[{st_idx}] requires 'stage_title'")
            raw_items = rst.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError(f"manifest case {slug!r} stage {st_title!r} requires non-empty 'items'")
            norm_items: list[dict[str, Any]] = []
            for it_idx, rit in enumerate(raw_items):
                if not isinstance(rit, dict):
                    raise ValueError(f"manifest item[{it_idx}] in {slug!r} must be an object")
                href = str(rit.get("href") or "").strip()
                it_title = str(rit.get("title") or "").strip().replace(" · ", " — ")
                if not href or not it_title:
                    raise ValueError(f"manifest item[{it_idx}] in {slug!r} requires 'href' and 'title'")
                f_st = _claim_case_target(cspec, href, f"stage[{st_idx}].items[{it_idx}].href")
                it_date = str(rit.get("date") or "").strip() or _extract_date(href, f_st.st_mtime)
                case_dates.append(it_date)
                pdf_href = str(rit.get("pdf_href") or "").strip()
                if pdf_href:
                    _claim_case_target(cspec, pdf_href, f"stage[{st_idx}].items[{it_idx}].pdf_href")
                cat = str(rit.get("category") or "expert").strip().lower()
                if cat not in VALID_CATEGORIES:
                    raise ValueError(f"invalid item category {cat!r} in case {slug!r}; expected { sorted(VALID_CATEGORIES) }")
                norm_items.append(
                    {
                        "href": href,
                        "title": it_title,
                        "date": it_date,
                        "size": f_st.st_size,
                        "tier_tag": str(rit.get("tier_tag") or "归档报告").strip(),
                        "desc": str(rit.get("desc") or "").strip().replace(" · ", " — "),
                        "category": cat,
                        "pdf_href": pdf_href,
                        "extras": _normalize_extras(
                            rit.get("extras"),
                            claim_fn=lambda h, lbl: _claim_case_target(cspec, h, lbl),
                            field_prefix=f"stage[{st_idx}].items[{it_idx}]",
                        ),
                    }
                )
                total_items += 1
            period = str(rst.get("period") or "").strip()
            if not period:
                st_dates = [x["date"] for x in norm_items]
                period = st_dates[0] if len(set(st_dates)) == 1 else f"{min(st_dates)} 至 {max(st_dates)}"
            norm_stages.append(
                {
                    "stage_title": st_title,
                    "period": period,
                    "default_open": bool(rst.get("default_open", st_idx == 0)),
                    "items": norm_items,
                }
            )

        latest_date = str(rc.get("latest_date") or "").strip() or (
            max(case_dates) if case_dates else datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        )
        all_dates.append(latest_date)

        raw_tiers = rc.get("tiers")
        if not isinstance(raw_tiers, list) or not (1 <= len(raw_tiers) <= 3):
            raise ValueError(f"manifest case {slug!r} requires 1..3 entries in 'tiers'")
        norm_tiers: list[dict[str, Any]] = []
        for t_idx, rt in enumerate(raw_tiers):
            if not isinstance(rt, dict):
                raise ValueError(f"manifest case {slug!r} tier[{t_idx}] must be an object")
            t_num = int(rt.get("tier", t_idx + 1))
            if t_num not in (1, 2, 3):
                raise ValueError(f"manifest case {slug!r} tier number must be 1, 2, or 3; got {t_num!r}")
            def_code, def_lbl, def_aud = default_tier_meta[t_num]
            p_href = str(rt.get("primary_href") or rt.get("href") or "").strip()
            t_title = str(rt.get("title") or "").strip().replace(" · ", " — ")
            if not p_href or not t_title:
                raise ValueError(f"manifest case {slug!r} tier[{t_idx}] requires 'primary_href' and 'title'")
            p_st = _claim_case_target(cspec, p_href, f"tier[{t_idx}].primary_href")
            pdf_href = str(rt.get("pdf_href") or "").strip()
            if pdf_href:
                _claim_case_target(cspec, pdf_href, f"tier[{t_idx}].pdf_href")
            t_date = str(rt.get("date") or "").strip() or _extract_date(p_href, p_st.st_mtime)
            norm_tiers.append(
                {
                    "tier": t_num,
                    "tier_code": str(rt.get("tier_code") or def_code).strip(),
                    "tier_label": str(rt.get("tier_label") or def_lbl).strip(),
                    "audience": str(rt.get("audience") or def_aud).strip(),
                    "status_note": str(rt.get("status_note") or "").strip(),
                    "date": t_date,
                    "title": t_title,
                    "note": str(rt.get("note") or "").strip().replace(" · ", " — "),
                    "primary_href": p_href,
                    "primary_label": str(rt.get("primary_label") or "打开报告").strip(),
                    "pdf_href": pdf_href,
                    "extras": _normalize_extras(
                        rt.get("extras"),
                        claim_fn=lambda h, lbl: _claim_case_target(cspec, h, lbl),
                        field_prefix=f"tier[{t_idx}]",
                    ),
                }
            )

        badge = str(rc.get("badge") or "临床与照护归档").strip().replace(" · ", " — ")
        case_obj = {
            "id": cid,
            "slug": slug,
            "is_patient": cspec["is_patient"],
            "name": name,
            "badge": badge,
            "short_status": str(rc.get("short_status") or f"共 {total_items} 项归档").strip(),
            "summary": str(rc.get("summary") or "本病例最新三层置顶报告与分阶段历史归档。").strip().replace(" · ", " — "),
            "latest_date": latest_date,
            "standalone_file": cspec["standalone_file"],
            "trusted_files": tuple(sorted(cspec["trusted_files"])),
            "trusted_inodes": tuple(sorted(cspec["trusted_inodes"])),
            "tiers": norm_tiers,
            "stages": norm_stages,
        }
        _assert_case_links_owned(case_obj, aliases=aliases, root_fd=root_fd, require_trusted_inventory=True)
        norm_cases.append(case_obj)

    updated_at = str(raw_manifest.get("updated_at") or "").strip() or (
        max(all_dates) if all_dates else datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    )
    return {
        "portal_title": (title_override or str(raw_manifest.get("portal_title") or "MedCare 医疗报告门户")).strip().replace(" · ", " — "),
        "portal_subtitle": (
            subtitle_override
            or str(raw_manifest.get("portal_subtitle") or "按阅读对象分层直达，完整历史报告时间轴归档")
        ).strip().replace(" · ", " — "),
        "updated_at": updated_at,
        "cases": norm_cases,
    }


def _render_extra_btn(extra: Mapping[str, str]) -> str:
    href = encode_href(extra["href"])
    kind = extra.get("kind", "")
    icon = ICONS["cube"] if kind == "3d" else (ICONS["calendar"] if kind == "calendar" else ICONS["open"])
    label = html.escape(extra["label"])
    return (
        f'<a class="btn btn-subtle" href="{href}" target="_blank" rel="noopener" '
        f'data-track-title="{label}">{icon}<span>{label}</span></a>'
    )


def _render_case_panel(case: Mapping[str, Any], *, standalone: bool, hidden: bool) -> str:
    cid = html.escape(case["id"])
    name = html.escape(case["name"])
    badge = html.escape(case["badge"])
    summary = html.escape(case["summary"])
    latest_date = html.escape(case["latest_date"])
    hidden_attr = " hidden" if hidden else ""

    share_msg = html.escape(
        f"【{case['name']}医疗报告索引】\n含最新三层报告与完整历史归档（仅本病例，局域网直开）：\n"
    )

    standalone_actions = ""
    if not standalone and case.get("standalone_file"):
        s_href = encode_href(case["standalone_file"])
        standalone_actions = (
            f'<div class="case-actions">'
            f'<a class="btn" href="{s_href}" target="_blank" rel="noopener">{ICONS["share"]}<span>单病例独立页</span></a>'
            f'<button type="button" class="btn btn-subtle" data-copy-path="{s_href}" data-share-prefix="{share_msg}">{ICONS["msg"]}<span>复制转发话术</span></button>'
            f'</div>'
        )
    elif standalone:
        standalone_actions = (
            f'<div class="case-actions">'
            f'<span class="chip chip-accent">{ICONS["shield"]}<span>仅含本病例（隔离视图）</span></span>'
            f'<button type="button" class="btn btn-subtle" data-copy-self="1" data-share-prefix="{share_msg}">{ICONS["msg"]}<span>复制转发话术</span></button>'
            f'<button type="button" class="btn btn-subtle" data-copy-self="1">{ICONS["copy"]}<span>复制本页链接</span></button>'
            f'</div>'
        )
    else:
        standalone_actions = (
            f'<div class="case-actions">'
            f'<button type="button" class="btn btn-subtle" data-copy-self="1">{ICONS["copy"]}<span>复制门户链接</span></button>'
            f'</div>'
        )

    tier_cards_html: list[str] = []
    for idx, t in enumerate(case["tiers"]):
        p_href = encode_href(t["primary_href"])
        pdf_btn = ""
        if t.get("pdf_href"):
            pdf_href = encode_href(t["pdf_href"])
            pdf_btn = (
                f'<a class="btn" href="{pdf_href}" target="_blank" rel="noopener" '
                f'data-track-title="{html.escape(t["title"])}（PDF）">{ICONS["pdf"]}<span>PDF 转发</span></a>'
            )
        extras_html = "".join(_render_extra_btn(e) for e in t.get("extras", []))
        btn_cls = "btn btn-primary" if idx == 0 else "btn"
        prim_attr = ' data-primary-action="1"' if idx == 0 else ""
        status_note_html = (
            f'<span class="tier-status-note">{html.escape(t["status_note"])}</span>'
            if t.get("status_note")
            else ""
        )
        search_blob = html.escape(
            f"{t['tier_label']} {t['audience']} {t['title']} {t['note']} {t['date']}".lower()
        )
        tier_cards_html.append(
            f'<article class="tier-card" data-tier="{int(t["tier"])}" data-searchable="{search_blob}">'
            f'<div>'
            f'<div class="tier-card-top">'
            f'<span class="tier-badge-wrap">'
            f'<span class="tier-num num">{html.escape(t["tier_code"])}</span>'
            f'<span class="tier-tag">{html.escape(t["tier_label"])}</span>'
            f'</span>'
            f'<span class="tier-date num">{html.escape(t["date"])}</span>'
            f'</div>'
            f'<div class="tier-audience-row">'
            f'<span class="tier-audience">{html.escape(t["audience"])}</span>'
            f'{status_note_html}'
            f'</div>'
            f'<h3 class="tier-title">{html.escape(t["title"])}</h3>'
            f'<p class="tier-note">{html.escape(t["note"])}</p>'
            f'</div>'
            f'<div class="btn-row">'
            f'<a class="{btn_cls}"{prim_attr} href="{p_href}" target="_blank" rel="noopener" data-track-title="{html.escape(t["title"])}">'
            f'{ICONS["open"]}<span>{html.escape(t["primary_label"])}</span></a>'
            f'{pdf_btn}'
            f'<button type="button" class="btn btn-subtle" data-copy-path="{p_href}">{ICONS["copy"]}<span>复制链接</span></button>'
            f'{extras_html}'
            f'</div>'
            f'</article>'
        )

    stages_html: list[str] = []
    total_items = 0
    for st in case["stages"]:
        rows_html: list[str] = []
        for item in st["items"]:
            total_items += 1
            size_label = format_size(int(item["size"]))
            href = encode_href(item["href"])
            has_pdf = "1" if item.get("pdf_href") else "0"
            pdf_btn = ""
            if item.get("pdf_href"):
                pdf_href = encode_href(item["pdf_href"])
                pdf_btn = (
                    f'<a class="btn" href="{pdf_href}" target="_blank" rel="noopener" '
                    f'data-track-title="{html.escape(item["title"])}（PDF）">{ICONS["pdf"]}<span>PDF 转发</span></a>'
                )
            extras_html = "".join(_render_extra_btn(e) for e in item.get("extras", []))
            cat = html.escape(item.get("category", "expert"))
            search_blob = html.escape(
                f"{st['stage_title']} {item['date']} {item['tier_tag']} {item['title']} {item['desc']}".lower()
            )
            desc_html = f'<p class="report-desc">{html.escape(item["desc"])}</p>' if item.get("desc") else ""
            rows_html.append(
                f'<div class="report-row" data-searchable="{search_blob}" data-cat="{cat}" data-has-pdf="{has_pdf}">'
                f'<div class="report-info">'
                f'<div class="report-meta">'
                f'<span class="report-date num">{html.escape(item["date"])}</span>'
                f'<span class="report-tag">{html.escape(item["tier_tag"])}</span>'
                f'<span class="report-size num">{size_label}</span>'
                f'</div>'
                f'<h4 class="report-title">{html.escape(item["title"])}</h4>'
                f'{desc_html}'
                f'</div>'
                f'<div class="report-actions">'
                f'<a class="btn" href="{href}" target="_blank" rel="noopener" data-track-title="{html.escape(item["title"])}">'
                f'{ICONS["open"]}<span>打开</span></a>'
                f'{pdf_btn}'
                f'<button type="button" class="btn btn-subtle" data-copy-path="{href}">{ICONS["copy"]}<span>复制</span></button>'
                f'{extras_html}'
                f'</div>'
                f'</div>'
            )
        open_attr = " open" if st.get("default_open", True) else ""
        default_open_flag = "1" if st.get("default_open", True) else "0"
        stages_html.append(
            f'<details class="stage-group" data-stage-group="1" data-default-open="{default_open_flag}"{open_attr}>'
            f'<summary class="stage-summary">'
            f'<span class="stage-title-wrap">{ICONS["chevron"]}<span class="stage-title">{html.escape(st["stage_title"])}</span></span>'
            f'<span class="stage-right">'
            f'<span class="stage-period num">{html.escape(st["period"])}</span>'
            f'<span class="stage-badge num">{len(st["items"])} 项</span>'
            f'</span>'
            f'</summary>'
            f'{"".join(rows_html)}'
            f'</details>'
        )

    filter_pills = (
        '<div class="timeline-toolbar">'
        '<div class="filter-pills" role="group" aria-label="按类型筛选历史报告">'
        '<button type="button" class="filter-pill" data-filter-cat="all" aria-pressed="true">全部归档</button>'
        '<button type="button" class="filter-pill" data-filter-cat="pdf" aria-pressed="false">含 PDF 转发</button>'
        '<button type="button" class="filter-pill" data-filter-cat="family" aria-pressed="false">家属与陪护</button>'
        '<button type="button" class="filter-pill" data-filter-cat="clinician" aria-pressed="false">门诊与沟通</button>'
        '<button type="button" class="filter-pill" data-filter-cat="expert" aria-pressed="false">专家与影像</button>'
        '<button type="button" class="filter-pill" data-filter-cat="tool" aria-pressed="false">模型与工具</button>'
        '</div>'
        '<button type="button" class="filter-pill" data-toggle-stages="1">展开全部历史</button>'
        '</div>'
    )

    return (
        f'<div class="case-panel" id="panel-{cid}" data-case-panel="{cid}" data-case-name="{name}"{hidden_attr}>'
        f'<section class="case-banner" aria-label="病例摘要">'
        f'<div class="case-banner-main">'
        f'<div class="case-head">'
        f'<h2 class="case-name">{name}</h2>'
        f'<span class="chip">{badge}</span>'
        f'<span class="chip num">最新 {latest_date}（共 {total_items} 项归档）</span>'
        f'</div>'
        f'<p class="case-desc">{summary}</p>'
        f'</div>'
        f'{standalone_actions}'
        f'</section>'
        f'<div class="section-head">'
        f'<h2 class="section-title">{ICONS["layers"]}<span>最新三层快捷直达</span></h2>'
        f'<span class="section-hint">按阅读对象分色标识，快速打开或转发对应版本</span>'
        f'</div>'
        f'<div class="tier-grid">{"".join(tier_cards_html)}</div>'
        f'<div class="section-head">'
        f'<h2 class="section-title">{ICONS["clock"]}<span>完整历史报告时间轴</span></h2>'
        f'<span class="section-hint">当期默认展开，早期历史可一键展开，网页版与 PDF 已自动合并</span>'
        f'</div>'
        f'{filter_pills}'
        f'<div class="stage-list">{"".join(stages_html)}</div>'
        f'<div class="empty-state" data-empty="1" hidden>当前筛选条件下暂无匹配报告，可切换筛选胶囊或清空关键词查看全部。</div>'
        f'</div>'
    )


def render_portal_html(
    *,
    title: str,
    subtitle: str,
    updated_at: str,
    cases: list[dict[str, Any]],
    standalone: bool,
    scope_key: str,
    aliases: Mapping[str, str] | None = None,
    root_fd: int | None = None,
    forbidden_other_files: frozenset[str] = frozenset(),
    forbidden_other_inodes: frozenset[tuple[int, int]] = frozenset(),
) -> str:
    eff_aliases = aliases or {}
    if standalone:
        if len(cases) > 1:
            raise ValueError("standalone portal page cannot render more than one case")
        if cases:
            _assert_case_links_owned(
                cases[0],
                aliases=eff_aliases,
                root_fd=root_fd,
                forbidden_other_files=forbidden_other_files,
                forbidden_other_inodes=forbidden_other_inodes,
                require_trusted_inventory=True,
            )

    overview_html = ""
    if not standalone and len(cases) > 1:
        cards = []
        for idx, c in enumerate(cases):
            count = sum(len(s["items"]) for s in c["stages"])
            sel = "true" if idx == 0 else "false"
            cards.append(
                f'<button type="button" class="case-card-tab" role="tab" aria-selected="{sel}" '
                f'aria-controls="panel-{html.escape(c["id"])}" data-case-tab="{html.escape(c["id"])}">'
                f'<span class="case-card-top">'
                f'<span class="case-card-name">{html.escape(c["name"])}</span>'
                f'<span class="case-card-count num">{count} 项</span>'
                f'</span>'
                f'<span class="case-card-meta">'
                f'<span>{html.escape(c["short_status"])}</span>'
                f'<span class="num">更新 {html.escape(c["latest_date"])}</span>'
                f'</span>'
                f'</button>'
            )
        overview_html = f'<nav class="case-overview-grid" role="tablist" aria-label="病例总览切换">{"".join(cards)}</nav>'

    if cases:
        panels_html = "".join(
            _render_case_panel(c, standalone=standalone, hidden=(not standalone and idx > 0))
            for idx, c in enumerate(cases)
        )
        search_html = (
            '  <section class="search-row" aria-label="搜索报告">\n'
            '    <label class="search-wrap" for="portal-search">\n'
            f'      <span class="search-icon">{ICONS["search"]}</span>\n'
            '      <input id="portal-search" class="search-input" type="search" placeholder="按关键词、类型、PDF 或日期筛选..." aria-label="筛选报告">\n'
            '    </label>\n'
            '    <div id="cross-hit-banner" class="cross-hit-banner" hidden></div>\n'
            '  </section>\n'
        )
    else:
        search_html = ""
        panels_html = (
            '  <section class="empty-state" aria-label="暂无报告">\n'
            '    <h2 class="empty-title">当前报告目录暂无已发布报告</h2>\n'
            '    <p class="empty-desc">运行 medcare build-papers 生成双轨临床与家属报告后，重新执行 medcare build-index 或刷新本页即可浏览。</p>\n'
            f'    <button type="button" class="btn btn-primary" data-primary-action="1" data-reload="1">{ICONS["refresh"]}<span>刷新门户列表</span></button>\n'
            '  </section>\n'
        )

    scope_note = (
        "本页为单病例独立视图，仅收录本病例已核验归档链接（静态筛选视图，不替代服务端访问控制）。"
        if standalone
        else (
            "本地局域网多病例总门户；对外分享给亲属或接诊医师可使用各病例独立视图页或单篇报告链接。"
            if len(cases) > 1
            else "本地局域网只读报告门户，零外网依赖。"
        )
    )
    js_code = JS_TEMPLATE.replace("__SCOPE_KEY__", json.dumps(scope_key))

    return (
        "<!doctype html>\n"
        f"{PORTAL_GENERATED_MARKER}\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n"
        f"<style>{CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="page">\n'
        '  <header class="topbar">\n'
        '    <div class="brand">\n'
        f'      <div class="brand-mark">{ICONS["shield"]}</div>\n'
        "      <div>\n"
        f'        <h1 class="brand-title">{html.escape(title)}</h1>\n'
        f'        <p class="brand-sub">{html.escape(subtitle)}</p>\n'
        "      </div>\n"
        "    </div>\n"
        '    <div class="topbar-meta">\n'
        '      <span class="status-pill"><span class="status-dot" aria-hidden="true"></span><span>局域网本地直连，离线零外网</span></span>\n'
        f'      <button type="button" id="theme-toggle" class="icon-btn" aria-label="切换浅色或深色主题">{ICONS["sun"]}<span>日夜切换</span></button>\n'
        "    </div>\n"
        "  </header>\n"
        f"  {overview_html}\n"
        '  <div id="recent-bar" class="recent-bar" hidden>\n'
        f'    <span class="recent-label">{ICONS["history"]}<span>最近查看</span></span>\n'
        '    <div id="recent-links" class="recent-links"></div>\n'
        "  </div>\n"
        f"{search_html}"
        f"  {panels_html}\n"
        '  <footer class="footer">\n'
        f"    <span>{html.escape(scope_note)}</span>\n"
        f'    <span class="num">索引更新日期：{html.escape(updated_at)}（MedCare 本地报告索引 v2）</span>\n'
        "  </footer>\n"
        "</main>\n"
        '<div id="toast" class="toast" role="status" aria-live="polite"></div>\n'
        f"<script>{js_code}</script>\n"
        "</body>\n"
        "</html>\n"
    )


def _resolve_output_destination(
    reports_dir: Path,
    root_fd: int,
    root_st: os.stat_result,
    *,
    raw_out_dir: str | Path | None = None,
    raw_output: str | Path | None = None,
) -> tuple[Path, int, os.stat_result, str, bool]:
    base_dir = reports_dir
    base_fd = root_fd
    base_st = root_st
    owns_fd = False

    if raw_out_dir is not None and str(raw_out_dir).strip():
        cand_dir, cand_fd, cand_st = _ensure_out_dir_nofollow(raw_out_dir)
        if (cand_st.st_dev, cand_st.st_ino) == (root_st.st_dev, root_st.st_ino):
            os.close(cand_fd)
        else:
            base_dir, base_fd, base_st, owns_fd = cand_dir, cand_fd, cand_st, True

    try:
        if not raw_output:
            return base_dir, base_fd, base_st, "index.html", owns_fd
        out_s = str(raw_output).strip()
        if not out_s or "\\" in out_s or "\x00" in out_s:
            raise ValueError(f"invalid --output path: {raw_output!r}")
        p = Path(out_s).expanduser()
        if ".." in p.parts:
            raise ValueError(f"unsafe parent traversal '..' forbidden in --output: {raw_output!r}")
        if not p.is_absolute():
            if len(p.parts) != 1 or not _is_safe_segment(p.name):
                raise ValueError(f"relative --output must be a safe filename: {raw_output!r}")
            return base_dir, base_fd, base_st, p.name, owns_fd
        if not _is_safe_segment(p.name):
            raise ValueError(f"unsafe --output filename: {p.name!r}")
        out_p_dir, out_p_fd, out_p_st = _ensure_out_dir_nofollow(p.parent)
        try:
            if raw_out_dir is not None and str(raw_out_dir).strip():
                if (out_p_st.st_dev, out_p_st.st_ino) != (base_st.st_dev, base_st.st_ino):
                    raise ValueError(f"conflicting --out-dir ({base_dir}) and --output ({raw_output})")
                return base_dir, base_fd, base_st, p.name, owns_fd
            if (out_p_st.st_dev, out_p_st.st_ino) == (root_st.st_dev, root_st.st_ino):
                return reports_dir, root_fd, root_st, p.name, False
            out_ret = (out_p_dir, out_p_fd, out_p_st, p.name, True)
            out_p_fd = -1
            return out_ret
        finally:
            if out_p_fd >= 0:
                os.close(out_p_fd)
    except BaseException:
        if owns_fd and base_fd >= 0:
            os.close(base_fd)
        raise


def build_portal_index(
    reports_dir: str | Path,
    *,
    out_dir: str | Path | None = None,
    manifest_path: str | Path | None = None,
    aliases_file: str | Path | None = None,
    output: str | Path | None = None,
    mode: str = "auto",
    standalone: bool = True,
    force: bool = False,
    title: str = "",
    subtitle: str = "",
) -> dict[str, Any]:
    if mode not in ("auto", "manifest", "discover"):
        raise ValueError(f"invalid mode {mode!r}; expected auto|manifest|discover")

    canon_rdir, root_fd, root_st = _open_dir_nofollow(reports_dir)
    out_fd = -1
    owns_out_fd = False
    try:
        resolved_out_dir, out_fd, out_st, out_leaf, owns_out_fd = _resolve_output_destination(
            canon_rdir,
            root_fd,
            root_st,
            raw_out_dir=out_dir,
            raw_output=output,
        )
        aliases = load_portal_aliases(aliases_file, root_fd=root_fd)

        eff_mode = mode
        raw_manifest: Any = None
        manifest_source: str | None = None
        if manifest_path:
            if mode == "discover":
                raise ValueError("--manifest cannot be combined with --mode discover")
            raw_manifest = _read_external_json_nofollow(manifest_path, label="portal manifest")
            manifest_source = str(Path(manifest_path).expanduser().resolve(strict=False))
            eff_mode = "manifest"
        elif mode == "manifest":
            _, mf_bytes = _read_rel_file_at_fd(root_fd, ["reports-manifest.json"], max_bytes=8_388_608)
            raw_manifest = json.loads(mf_bytes.decode("utf-8"))
            manifest_source = str(canon_rdir / "reports-manifest.json")
        elif mode == "auto":
            try:
                _, mf_bytes = _read_rel_file_at_fd(root_fd, ["reports-manifest.json"], max_bytes=8_388_608)
            except FileNotFoundError:
                eff_mode = "discover"
            else:
                raw_manifest = json.loads(mf_bytes.decode("utf-8"))
                manifest_source = str(canon_rdir / "reports-manifest.json")
                eff_mode = "manifest"

        reserved_root_names, root_numbered_prefixes = _collect_root_collision_state(
            root_fd,
            separate_out_dir=owns_out_fd,
            aliases=aliases,
        )

        if eff_mode == "manifest":
            model = _load_validated_manifest_model(
                raw_manifest,
                root_fd=root_fd,
                aliases=aliases,
                output_leaf=out_leaf,
                standalone_enabled=standalone,
                reserved_root_names=reserved_root_names,
                root_numbered_prefixes=root_numbered_prefixes,
                title_override=title,
                subtitle_override=subtitle,
            )
        else:
            model = _discover_portal_model(
                root_fd,
                output_leaf=out_leaf,
                standalone_enabled=standalone,
                reserved_root_names=reserved_root_names,
                title_override=title,
                subtitle_override=subtitle,
            )

        cases = model["cases"]
        other_files_by_idx: list[frozenset[str]] = []
        other_inodes_by_idx: list[frozenset[tuple[int, int]]] = []
        for idx, case in enumerate(cases):
            other_trusted: set[str] = set()
            other_inodes: set[tuple[int, int]] = set()
            for o_idx, other_case in enumerate(cases):
                if o_idx == idx:
                    continue
                if (
                    case.get("is_patient", True)
                    or other_case.get("is_patient", True)
                    or case.get("standalone_file")
                    or other_case.get("standalone_file")
                ):
                    other_trusted.update(other_case.get("trusted_files") or ())
                    other_inodes.update(
                        (int(pair[0]), int(pair[1])) for pair in (other_case.get("trusted_inodes") or ())
                    )
            f_files = frozenset(other_trusted)
            f_inodes = frozenset(other_inodes)
            other_files_by_idx.append(f_files)
            other_inodes_by_idx.append(f_inodes)
            _assert_case_links_owned(
                case,
                aliases=aliases,
                root_fd=root_fd,
                forbidden_other_files=f_files,
                forbidden_other_inodes=f_inodes,
                require_trusted_inventory=True,
            )

        _preflight_portal_output_at_fd(out_fd, resolved_out_dir, out_leaf, force=force)
        for case in cases:
            sfile_chk = case.get("standalone_file") or ""
            if sfile_chk:
                _preflight_portal_output_at_fd(out_fd, resolved_out_dir, sfile_chk, force=force)

        portal_html = render_portal_html(
            title=model["portal_title"],
            subtitle=model["portal_subtitle"],
            updated_at=model["updated_at"],
            cases=cases,
            standalone=False,
            scope_key="medcare-recent-portal",
            aliases=aliases,
            root_fd=root_fd,
        )
        written_main = _atomic_write_portal_html_at_fd(
            out_fd, resolved_out_dir, out_st, out_leaf, portal_html, force=force
        )

        standalone_written: list[str] = []
        keep_leaves: set[str] = {out_leaf}
        for idx, case in enumerate(cases):
            sfile = case.get("standalone_file") or ""
            if not sfile:
                continue
            single_html = render_portal_html(
                title=f"{case['name']}个人医疗报告索引",
                subtitle=f"{case['badge']}，三层最新置顶与历史报告时间轴",
                updated_at=case["latest_date"],
                cases=[case],
                standalone=True,
                scope_key=f"medcare-recent-{case['slug']}",
                aliases=aliases,
                root_fd=root_fd,
                forbidden_other_files=other_files_by_idx[idx],
                forbidden_other_inodes=other_inodes_by_idx[idx],
            )
            sp = _atomic_write_portal_html_at_fd(
                out_fd, resolved_out_dir, out_st, sfile, single_html, force=force
            )
            standalone_written.append(str(sp))
            keep_leaves.add(sfile)

        if owns_out_fd:
            _prune_stale_portal_html_at_fd(out_fd, keep_leaves)

        total_reports = sum(len(st["items"]) for c in cases for st in c["stages"])
        return {
            "schema": PORTAL_SCHEMA,
            "ok": True,
            "mode": eff_mode,
            "reports_dir": str(canon_rdir),
            "out_dir": str(resolved_out_dir),
            "manifest": manifest_source,
            "output": str(written_main),
            "standalone_pages": standalone_written,
            "case_count": len(cases),
            "cases": [c["slug"] for c in cases],
            "report_count": total_reports,
            "updated_at": model["updated_at"],
        }
    finally:
        if owns_out_fd and out_fd >= 0:
            os.close(out_fd)
        os.close(root_fd)
