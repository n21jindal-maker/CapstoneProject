# Source Mapping — Groww Scheme Pages (Spike 1.0)

> **Disclaimer:** Facts-only. No investment advice.

**Plan task:** [1.0 Source-structure spike](implementation-plan.md#4-phase-1--knowledge-layer-m1) · **Architecture:** [§6.1 Parsing strategy](architecture.md#61-ingestion-pipeline), [§18 decision 5](architecture.md#18-open-decisions)
**Spike run:** 2026-11-24, with `src/ingestion/fetcher.py` (polite: robots.txt checked, 1 request/s). All 5 registered pages returned HTTP 200 HTML (0.40–0.51 MB) with no redirects.

---

## 1. Decisions

| # | Question | Decision |
|---|---|---|
| D1 | Server-rendered HTML or embedded JSON? | **Embedded JSON.** Every page is a Next.js page carrying the full fund record in `<script id="__NEXT_DATA__">` at `props.pageProps.mfServerSideData`. The schema is identical on all 5 pages. |
| D2 | Use the HTML at all? | **Only as a cross-check in tests, never as a source.** The facts are also server-rendered, but the class names carry build hashes (`exitLoadStampDutyTax_heading__QOf4f`, `fundManagement_container__AjJp9`) that change on every Groww deploy. The page's generated summary text is also wrong in at least one place: it calls the AMC's total AUM the fund's AUM (§5). |
| D3 | Which JSON fields? | **Only the fields in §3.** They were checked against what the page displays. The JSON also has **stale fields** that contradict the page (`fund_manager`, `nfo_risk`); the parser must never read them (§5). |
| D4 | Statement / capital-gains download steps (arch §18 decision 5) | **Absent from all scheme pages.** Add two Groww help articles (statement steps) to the registry as `document_type: help_article` (§6). **Capital-gains report download steps stay "not covered"**: Groww's MF article for it renders no content server-side. |

---

## 2. Page Structure

```
<script id="__NEXT_DATA__" type="application/json">
  { "page": "...", "props": { "pageProps": { "mfServerSideData": { ...fund record... } } } }
</script>
```

- **Extraction:** find the script by `id="__NEXT_DATA__"`, `json.loads` its text, take `props.pageProps.mfServerSideData`.
- **Parse-empty signal:** a page that fetched OK but has no `__NEXT_DATA__`, invalid JSON, or no `mfServerSideData` is **`ingestion_parse_empty`** (arch §6.1). That is the likely signature of a Groww redesign (R4, edge case 1.3).
- **Size:** the JSON is ~220–250 k characters per page, mostly holdings, peer comparisons, returns and manager bios that the corpus does not use.

---

## 3. Field Mapping

Paths are relative to `mfServerSideData`. "Page label" is the text the rendered page shows next to the value; tests can use it to confirm the JSON still matches the page.

| `section_key` | JSON field(s) | Page label | Parser notes |
|---|---|---|---|
| `expense_ratio` | `expense_ratio` (string, %), as-of date `historic_fund_expense[0].as_on_date` (changes daily: keep it in chunk metadata, not the text) | "Expense ratio 0.99%" | Total expense ratio; matches the page. `base_expense_ratio` is lower and **not** shown — don't use it. History entries are floats; top-level is a string. |
| `exit_load` | `exit_load` (string) | "Exit load, stamp duty and tax → Exit load" | ELSS value is `"Nil"`. `historic_exit_loads` holds superseded loads (e.g. "1% within 18 months", 2015). Don't chunk them, or retrieval may return an old load. |
| `minimum_sip` | `min_sip_investment` | "Min. for SIP ₹100" | Only when `sip_allowed` is true. |
| `minimum_lumpsum` | `min_investment_amount` (first), `mini_additional_investment` (additional) | "Min. for 1st investment", "Min. for 2nd investment" | Only when `lumpsum_allowed` is true. |
| `elss_lock_in` | `lock_in` `{years, months, days}`; also `additional_details.lock_in_yrs` | "3Y Lock-in" | All-null on non-ELSS schemes. |
| `riskometer` | `return_stats[0].risk` | "Very High Risk" | **Not `nfo_risk`** (stale, §5). `return_stats[0]` also holds returns — take only `.risk`. |
| `risk_classification` | `category`, `sub_category`, plus `return_stats[0].risk` | "Equity · Small Cap · Very High Risk" | Same source as `riskometer` plus the SEBI category. |
| `benchmark` | `benchmark_name` (full); `benchmark` (short form) | "Fund benchmark NIFTY 100 Total Return Index" | Put both in the chunk so "NIFTY 100 TRI" also retrieves it. |
| `fund_manager` | `fund_manager_details[].person_name`, `.date_from` | "Fund management · Rahul Baijal · Jul 2022 – Present" | **Not `fund_manager`** (stale, §5). Every scheme lists 2 current managers. `date_from` is IST midnight stored as UTC (`2022-07-28T18:30:00.000Z` = 29 Jul 2022 IST) — convert to IST **before** taking the date. Skip `education`, `experience`, `funds_managed`. |
| `underlying_etf` | `holdings[]` where `nature_name == "MF"`, plus `description` | "Holdings: HDFC Gold ETF … 100.04%" | Gold FoF only. The weight changes; the stable fact is the objective ("invests in units of HDFC Gold Exchange Traded Fund"). |
| `expense_structure` | `expense_ratio` | "Expense ratio 0.20%" | Gold FoF: only the FoF's own expense ratio is on the page. The underlying ETF's expense ratio is **absent**. |
| `overview` *(generic)* | `scheme_name`, `fund_house`, `category`, `sub_category`, `plan_type`, `description` | Page header; "Investment Objective" | `description` is the scheme's investment objective. |
| `tax` *(generic)* | `category_info.tax_impact`, `stamp_duty` | "Tax implication", "Stamp duty on investment" | Explains how gains are taxed; it does **not** give report download steps. |
| `section_80c` | — | — | **Absent** from all pages, in both JSON and HTML. |

**Never ingest** (out of scope or compliance risk): `return_stats` other than `.risk`, `sip_return`, `simple_return`, `stats`, `nav`, `aum`, `groww_rating`, `crisil_rating`, `peerComparison`, `holdings` (except the gold FoF's underlying ETF), `fund_news`, `fund_events`, `amc_info`, `analysis`, and every `category_info` field except `tax_impact`. Returns and ratings must never reach a reply (arch §9.1). NAV and AUM change daily and would also defeat the content-hash diff (task 1.4).

---

## 4. Coverage Matrix

✅ present · ❌ absent → `topic_missing` · — not applicable

| Topic | Large Cap | Mid Cap | Small Cap | ELSS | Gold ETF FoF |
|---|---|---|---|---|---|
| Expense ratio | ✅ | ✅ | ✅ | ✅ | ✅ |
| Exit load | ✅ | ✅ | ✅ | ✅ (Nil) | ✅ |
| Minimum SIP | ✅ | ✅ | ✅ | ✅ | ❌ (not open on Groww, shown "--") |
| Minimum lump sum | ✅ | ✅ | ✅ | ✅ | ❌ (same) |
| ELSS lock-in | — | — | — | ✅ | — |
| Riskometer | ✅ | ✅ | ✅ | ✅ | ✅ |
| Benchmark | ✅ | ✅ | ✅ | ✅ | ✅ |
| Fund manager | ✅ | ✅ | ✅ | ✅ | ✅ |
| Underlying ETF | — | — | — | — | ✅ |
| Expense structure (FoF + ETF) | — | — | — | — | Partial: FoF only |
| Section 80C | — | — | — | ❌ | — |
| Statement download steps | ❌ | ❌ | ❌ | ❌ | ❌ → help articles (§6) |
| Capital-gains report download steps | ❌ | ❌ | ❌ | ❌ | ❌ → not covered (§6) |

**Gold FoF minimums.** The JSON has `0` for all three minimums, alongside `available_for_investment`, `sip_allowed` and `lumpsum_allowed` all `false`. The page shows "--". The parser must **not** emit "minimum ₹0". It records `topic_missing` for both minimum topics.

### Observed values (2026-11-24)

For reference when building the golden set (task 1.13). Values change, so re-check them before labelling.

| Field | Large Cap | Mid Cap | Small Cap | ELSS | Gold ETF FoF |
|---|---|---|---|---|---|
| Page scheme name | HDFC Large Cap Fund Direct Growth | HDFC Mid Cap Fund Direct Growth | HDFC Small Cap Fund Direct Growth | HDFC ELSS Tax Saver Fund Direct Plan Growth | HDFC Gold ETF Fund of Fund Direct Plan Growth |
| Expense ratio (as of 19 Nov 2026) | 0.99% | 0.73% | 0.79% | 1.18% | 0.20% |
| Exit load | 1% if redeemed within 1 year | 1% if redeemed within 1 year | 1% if redeemed within 1 year | Nil | 1% if redeemed within 15 days |
| Min SIP / 1st / additional | ₹100 / ₹100 / ₹100 | ₹100 / ₹100 / ₹100 | ₹100 / ₹100 / ₹100 | ₹500 / ₹500 / ₹500 | — |
| Lock-in | — | — | — | 3 years | — |
| Riskometer | Very High | Very High | Very High | Very High | High |
| Benchmark | NIFTY 100 TRI | NIFTY Midcap 150 TRI | BSE 250 SmallCap TRI | NIFTY 500 TRI | Domestic Price of Gold |
| Fund managers (since, IST) | Rahul Baijal (29 Jul 2022), Dhruv Muchhal (22 Jun 2023) | Chirag Setalvad (1 Jan 2013), Dhruv Muchhal (22 Jun 2023) | Dhruv Muchhal (22 Jun 2023), Chirag Setalvad (28 Jun 2014) | Amar Kalkundrikar (8 Dec 2025), Dhruv Muchhal (22 Jun 2023) | Arun Agarwal (15 Feb 2023), Nandita Menezes (29 Mar 2025) |

---

## 5. Traps Found

| Trap | Evidence | Rule for the parser |
|---|---|---|
| **Stale `fund_manager`** | Large Cap JSON `fund_manager: "Prashant Jain"`, but the page shows Rahul Baijal (Jul 2022 – Present). ELSS: JSON "Vinay Kulkarni", page Amar Kalkundrikar. Gold: JSON "Krishan Daga", page Arun Agarwal. | Use `fund_manager_details`. |
| **Stale `nfo_risk`** | "Moderately High" on all 5, but the page shows "Very High Risk" (equity) and "High Risk" (gold). It appears to be the risk level at launch. | Use `return_stats[0].risk`. |
| **Wrong generated summary** | The gold page's prose says "The fund currently has an AUM of ₹9,33,671 Cr". That is HDFC MF's total AUM; the fund's own AUM is ₹11,488.11 Cr. | Never ingest Groww's generated prose paragraphs. |
| **Zero means "not offered"** | Gold FoF minimums are `0` with every investment flag `false`. | Check the `*_allowed` flags first. |
| **UTC-encoded IST dates** | `date_from: "2023-06-21T18:30:00.000Z"` is 22 Jun 2023 IST. | Convert to IST before taking the date (Clock convention, arch §5.3, edge case C.1). |
| **Superseded loads** | `historic_exit_loads` lists 2013–2015 loads (e.g. Small Cap 2% / 1% / 0.5% over 36 months). | Use `exit_load` only. |
| **Wrong `category_info` labels** | `category_info` says Large, Mid and Small Cap and ELSS are all "Contra" funds ("Invests in stocks as per Contrarian investment strategy"). None of them is a contra fund. | Read only `category_info.tax_impact`, which matches the page. |
| **Renamed scheme** | Registry: "HDFC Mid Cap Opportunities Fund - Direct Plan Growth". Page: "HDFC Mid Cap Fund Direct Growth". | Use the page's `scheme_name` in chunks. Keep the old name as an alias for scheme matching (task 1.7). |
| **Emails differ between JSON and HTML** | The CAS article's JSON has `donotreply@camsonline.com`; the served HTML shows "[email protected]" (Cloudflare email obfuscation). | Read the JSON. The chunker redacts the address anyway (PII scan at chunk time). |
| **`*` and `$` in robots.txt** | Groww's robots.txt has `Disallow: /pages/*` and `Allow: /mutual-funds/compare$`. | Already handled by the RFC 9309 parser. Scheme pages and `/help/` are allowed. |

---

## 6. Help Articles (arch §18 decision 5)

Groww lists its help articles in `https://groww.in/support-sitemap.xml` (956 URLs; named in robots.txt). Help pages are Next.js pages too. The article is at `props.pageProps.initialLandingData[1]`, with `questionTitle` and `answerHtml` (the steps as an HTML list), and is also server-rendered as visible text.

| Topic | Article | Status |
|---|---|---|
| ELSS tax statement download | `https://groww.in/help/mutual-funds/order/how-to-download-tax-statement--for-elss--77` | ✅ Steps present: Profile → Reports → Tax → "Mutual Fund - ELSS statement" → Download; password is PAN in capitals |
| Consolidated Account Statement (CAS) | `https://groww.in/help/mutual-funds/mf-track-and-switch/how-to-generate-my-consolidated-account-statement--cas--from-the-cams-website--60` | ✅ Steps present (CAMS website → MF Investor → Statement → CAS, with the field values to enter) |
| MF capital-gains report download | `https://groww.in/help/mutual-funds/mf-others/how-to-download-capital-gain-report--50` | ❌ In the sitemap, but the server returns `initialLandingData[1] = null` and no article text, so there is nothing to ingest. Its data would only load from Groww's API, and robots.txt disallows `/v1/api/*`. |
| Stocks capital-gains / P&L reports | `…/help/stocks/sx-reports/what-is-a-capital-gain-or-tax-p-l-report--20`, `…/help/my-account/ma-others/where-can-i-get-the-profit-loss-statement-for-tax` | Not used: both cover stocks and F&O only. Inferring the MF steps from them would invent a fact. |

**Decision:**
- Add the two ✅ articles to the registry.
- A capital-gains download question gets **"not covered"**, naming what was searched.
- Re-check article `--50` when the registry is next reviewed.

**Registry shape (added in task 1.2).** These articles are not schemes. As ordinary `sources` entries they would have broken three assumptions, so `SchemeSource.is_scheme_independent` marks them, and `active_schemes()` leaves them out:

1. The parser only knows scheme pages.
2. Task 1.5's "fail loudly if any *scheme* yields zero data" would count them as schemes.
3. Task 1.7's scheme filter would hide them from scheme-specific questions.

The entries as added to `config/source_registry.yaml`:

```yaml
  - scheme_id: "groww-help-elss-tax-statement"   # source id; not a scheme
    scheme_name: "Groww Help: How to download the ELSS tax statement"
    source_url: "https://groww.in/help/mutual-funds/order/how-to-download-tax-statement--for-elss--77"
    document_type: "help_article"
    domain: "groww.in"
    active: true
    topics: [statement_download]

  - scheme_id: "groww-help-cas"
    scheme_name: "Groww Help: How to generate a Consolidated Account Statement (CAS)"
    source_url: "https://groww.in/help/mutual-funds/mf-track-and-switch/how-to-generate-my-consolidated-account-statement--cas--from-the-cams-website--60"
    document_type: "help_article"
    domain: "groww.in"
    active: true
    topics: [statement_download]
```

---

## 7. Follow-ups for Later Tasks

| Task | Action |
|---|---|
| 1.2 Parser | Implement §2 extraction and §3 mapping, and the §5 rules. Add a `help_article` parser for `initialLandingData[1].answerHtml`. Build **trimmed JSON fixtures** from these pages (only the mapped fields) rather than committing ~0.5 MB of third-party HTML per scheme. Add a test that cross-checks a few mapped values against the page labels in §3. |
| 1.2 Registry | Give every scheme the full set of topics it actually has (§4), so `topic_missing` catches regressions. Today Large Cap lists only 4 of its 7. Update `scheme_name` to the page names (§4 table). |
| 1.4 Diff | Hash only the mapped fields. Expense ratios move by 0.01 from day to day, so expect `expense_ratio` chunks to re-embed most weeks. |
| 1.7 Retriever | Scheme aliases: page name, registry name, old names ("Mid Cap Opportunities"), short forms ("HDFC Small Cap"). Help articles are not filtered out by scheme. |
| 1.13 Golden set | Topics marked ❌ in §4 are the "not covered" cases: Section 80C, gold FoF minimums, MF capital-gains download, the underlying ETF's expense ratio. |

> **Disclaimer:** Facts-only. No investment advice.
