# Telegram source validation — 1C freelance demand

**Task:** RADAR PROJECT | TELEGRAM SOURCE DISCOVERY (P1, read-only).
**Probe window:** 2026-11-21, 16:55–17:07 UTC (21:55–22:07 local, UTC+5).
**Scope:** six named Telegram sources, public HTTP only, bounded sample of up to 50 publications per source.
**Tooling:** `tests/telegram_source_research.py` (untracked diagnostic utility, `urllib` + `html.parser`, no third-party packages), plus manual inspection of the extracted texts.
**Not done:** no Telegram account, no Bot API, no MTProto/Telethon, no cookies, no tokens, no CAPTCHA or 403/429 bypass, no historical mass crawl, no persistent content archive, no calls to Jev or DeepSeek, no changes to production code, databases, `.env`, or Git state.

**Git state before and after:** `main`, 18 modified and 61 untracked paths preserved untouched; the only new file is this document. Nothing staged, nothing committed.

---

## 1. Summary

| # | Source | Type | HTTP preview | Commercial 1C relevance | Score | Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `freelance_1c_updates` (1С:Фриланс) | channel, 438 subs | full, 200 | **94 %** (47/50) | **91** | CORE — pilot |
| 2 | `distantwork_ru` (Биржа заказов 1С) | channel, 753 subs | full, 200 | **96 %** (48/50) | **87** | CORE — pilot |
| 3 | `ad_unions` (Ad-union) | channel, 2 941 subs | full, 200 | **4 %** (2/50) | **31** | LOW_VALUE — watchlist |
| 4 | `digitaltender` (DIGITAL Tender) | channel, 21 550 subs | full, 200 | **0 %** (0/50) | **34** | LOW_VALUE — exclude |
| 5 | `freelansim_ru` (Хабр Фриланс) | channel, 3 005 subs | full, 200 | **~0.3 %** (1 of 357 listings) | **18** | LOW_VALUE — dead since 2025-02-28 |
| 6 | `freelancer_1C` (Фрилансер 1С) | **group**, 18 232 members | **none** | not measurable | n/a | NOT_HTTP_ACCESSIBLE |

The public `https://t.me/s/<name>` representation is technically viable for five of the six sources and supports pagination. The blocker for production use is not transport but **Telegram's content-licensing terms**, which prohibit scraping/aggregation of platform content and its use for AI systems without per-user consent (section 3).

---

## 2. HTTP accessibility

All requests were unauthenticated, one every 0.8–1.0 s. No 403, 429, CAPTCHA or geo-block was encountered.

| Source | `https://t.me/<name>` | `https://t.me/s/<name>` | Page size (p.1) | Response time | Public messages | Latest accessible post (UTC) | Subscribers / members |
| --- | --- | --- | --- | --- | --- | --- | --- |
| freelancer_1C | 200, 11 769 B, 1.12 s | 200, 11 492 B, 1.21 s | 11.5 KB | 1.1–1.2 s | **0** | — | 18 232 members, 2 297 online |
| distantwork_ru | 200, 11 281 B, 0.61 s | 200, 90 857 B, 1.92 s | 90.9 KB | 0.6–1.9 s | 20 / page | **2026-11-20 13:07** (`/2752`) | 753 |
| freelance_1c_updates | 200, 11 464 B, 0.66 s | 200, 114 080 B, 0.98 s | 114.1 KB | 0.7–1.5 s | 20 / page | **2026-11-21 10:56** (`/22699`) | 438 |
| freelansim_ru | 200, 12 019 B, 0.70 s | 200, 119 473 B, 0.95 s | 119.5 KB | 0.7–1.0 s | 20 / page | **2025-02-28 09:00** (`/5624`) | 3 005 |
| digitaltender | 200, 12 129 B, 0.64 s | 200, 123 026 B, 0.89 s | 123.0 KB | 0.6–0.9 s | 20 / page | **2026-11-21 07:33** (`/5646`) | 21 550 |
| ad_unions | 200, 13 747 B, 0.62 s | 200, 145 545 B, 2.11 s | 145.5 KB | 0.6–2.1 s | 20 / page | **2026-10-15 11:18** (`/5946`) | 2 941 |

Verified details:

- **Pagination works.** `https://t.me/s/<name>?before=<message_id>` returns the previous 20 posts. A deep page was confirmed for three sources (`distantwork_ru?before=2400` → 2380–2399; `freelance_1c_updates?before=20000` → 19980–19999; `digitaltender?before=5000` → 4959–4996). Each page carries `data-before` for the next step.
- **Message IDs, timestamps, views, permalinks and inline links are all present** in the preview HTML (`data-post`, `<time datetime>`, `tgme_widget_message_views`, `tgme_widget_message_date`, anchors inside the text).
- **`freelancer_1C` exposes no web preview at all.** Both `/freelancer_1C` and `/s/freelancer_1C` return 200 with the same 11.5 KB page: title, description, member counter and a "view in Telegram" action, zero `tgme_widget_message` nodes. `?before=` and single-message URLs (`/freelancer_1C/1`) behave the same way. This is a **group**, not a channel; groups are not rendered in the public web preview. Classification: **NOT_HTTP_ACCESSIBLE**.
- **Single-post permalinks are behind the app wall.** `https://t.me/<name>/<id>` returns 200 but contains no message widget; the post text is only exposed in `<meta property="og:description">` (truncated). Full text requires the `/s/` listing.
- **`https://t.me/robots.txt` returns 404** (no robots rules). Absence of a robots file is not permission — see section 3.
- **Deleted/hidden posts leave ID gaps.** Within the newest 20 posts: `freelance_1c_updates` 0 gaps, `freelansim_ru` 0, `distantwork_ru` 2 (2737, 2742), `ad_unions` 5 (5926, 5934–5937), `digitaltender` **22 of 42** IDs (5607–5614, 5617–5618, …). Any statistics derived from the preview undercount history.
- **Two `digitaltender` posts (5643, 5646) are marked `text_not_supported_wrap`** — content the web preview does not render. They are classified UNKNOWN, not empty.
- **One service message** was captured (`ad_unions/5924`, "Channel name was changed…"); service messages must be filtered by collectors.

---

## 3. Platform and legal restrictions (verified)

- **Telegram Terms of Service for Content Licensing** (`https://telegram.org/tos/content-licensing`, fetched 2026-11-21): "Access to user-generated content for any purpose other than ordinary, legitimate, and intended use of the Telegram platform as its user is prohibited." The only limited exception is operating a compliant Telegram client, bot or mini-app under the Telegram API Terms.
- The same document, section "Large Language Models and AI": Telegram "firmly prohibits the scraping, indexing, harvesting, aggregation or use of data obtained from its platform to train, fine-tune, validate or otherwise engage in the development, enhancement, benchmarking or deployment of artificial intelligence, machine learning models and similar technologies." Exceptions require **explicit, informed, affirmative and continued consent of each relevant user, limited to the specific content and chat**; consent is non-transferable.
- **Telegram API Terms of Service** (`https://core.telegram.org/api/terms`, 200): third-party clients/bots must comply; acting on behalf of users without consent and interfering with platform functionality are prohibited.
- **Consequence for Radar:** public visibility of a channel does not authorise automated collection, and it certainly does not authorise feeding that content to Jev/DeepSeek. A Telegram collector for Radar needs either (a) explicit consent of the channel owner(s) for this specific use, or (b) a licensed/authorised data route.
- **Relevant repo fact:** Radar already treats Telegram as a manual-only source and excludes Telegram leads from model processing — `radar/sources.py:160` (`telegram_lead`), `radar/settings.py:22–24` (`cloud_allowed` returns False for Telegram), `radar/pipeline.py:139`. No Telegram collector exists today; adding one is a deliberate policy decision, not a technical gap.
- **Source-specific rules not verified:** the `freelancer_1C` publication rules link (`https://telegra.ph/PR-03-26-12`) **could not be fetched** — `telegra.ph` does not resolve from this network (`nslookup` → "Non-existent domain"). Its rules therefore remain unread; do not assume they permit automated collection. The other five sources publish no separate rule page in their channel description.
- **Not attempted:** no CAPTCHA solving, no IP rotation, no user-agent spoofing beyond a normal browser string, no authenticated session.

---

## 4. Content quality

Classification per publication; a post may carry several work categories, so the primary category is counted once.

### 4.1 `distantwork_ru` — 50 posts, 2026-10-19 → 2026-11-20, 1.55 posts/day

Dedicated feed of 1C orders mirrored from **infostart.ru** (all 50 posts link to an `infostart.ru/project/#/orders/…` page).

| Category | Count |
| --- | --- |
| REAL_1C_CLIENT_ORDER | 42 |
| 1C_CONSULTATION | 6 |
| EMPLOYMENT_VACANCY | 1 |
| UNKNOWN | 1 |
| Duplicates | 0 |

Work mix (keyword-tagged, multi-label — one post can carry several categories): customization/reports/printed forms 28, integrations with sites, marketplaces, marking, KKT, printers, EDI and iiko 18, configuration/migration/recovery 7, consultation-type 7.

Commercial detail: **14/50 (28 %) carry an explicit budget** (2 000–300 000 RUB); **0 carry a contact** — the post is a title + budget + link, the customer dialogue happens on infostart; **0 carry a technical description** (the preview shows a one-line title, ≤ ~90 characters).

### 4.2 `freelance_1c_updates` — 50 posts, 2026-11-09 → 2026-11-21, 4.17 posts/day

Aggregator of **1clancer.ru** (36 links) and **fl.ru** (14 links); most posts repeat the original title, description and sometimes the budget.

| Category | Count |
| --- | --- |
| REAL_1C_CLIENT_ORDER | 42 |
| 1C_CONSULTATION | 5 |
| IRRELEVANT (CryptoPro setup ×2, Эвотор/ФНС without 1C) | 3 |
| EMPLOYMENT_VACANCY | 0 |
| Duplicate publications | 3 (22644=22675, 22665/22677=22663, 22699=22698) |

Work mix (keyword-tagged, multi-label): customization/reports 33, integrations with sites, marketplaces, marking, EDI, bank, iiko 24, configuration/migration 12, consultation-type 4.

Commercial detail: **6/50 (12 %) with an explicit budget** (1 000–120 000 RUB); **50/50 link to the original task**; **34/50 contain a technical description longer than 250 characters** (the richest text of all six sources).

### 4.3 `ad_unions` — 50 posts, 2026-08-06 → 2026-10-15, 0.71 posts/day, silent for 37 days

Business requests for IT development, dominated by website/CRM projects (Bitrix, Tilda, Vue/NestJS, InSales, WordPress).

| Category | Count |
| --- | --- |
| Client orders, non-1C (sites, CRM, design, branding) | 38 |
| Client orders whose scope includes a 1C integration (5901 B2B cabinet "интеграция с 1С", 5909 multibrand site "интеграции с 1С") | 2 |
| ADVERTISEMENT / SERVICE_OFFER (partner cases, statistics, relaunch notices) | 10 |
| Dedicated 1C orders | **0** |
| Duplicates | 0 |

Three further posts mention "1С-Битрикс" (5881, 5903, 5930) — that is a CMS, not 1C:Enterprise; 5884 states "1С используется только для бухгалтерии"; 5923 is a 1C-integration company ordering a **website redesign**, not 1C work. Counting those as 1C demand would inflate relevance to 14 % — the strict figure is 4 %.

The channel announced on 2026-10-15 (`/5946`) that it is rebuilding its product and "не будем форсировать поток публикаций" — hence the 37-day silence and the 5 ID gaps.

### 4.4 `digitaltender` — 50 posts, 2026-09-20 → 2026-11-21, 0.81 posts/day

21 550 subscribers, but the sample is entirely marketing/design/video/assistant vacancies: SMM, targetolog, copywriter, editor, designer, media buyer, UGC creator, personal assistant.

| Category | Count |
| --- | --- |
| EMPLOYMENT_VACANCY | 48 |
| UNKNOWN (unrenderable content) | 2 |
| 1C-related | **0** |
| Duplicates | 1 (5569/5579 identical copywriter text) |

Observed views fell from ~2.3–3.5 K in October to ~430–780 in the last week of the sample.

### 4.5 `freelansim_ru` — 50 digest posts, 2024-12-30 → 2025-02-28

Each post is a digest of 5–12 listings from Habr Freelance (357 individual listings in the sample). Categories are generic IT (WordPress, Python, bots, design, mobile).

| Category | Count |
| --- | --- |
| Individual listings | 357 |
| Listings mentioning 1C | **1** (`/5567`, "Обновить Модуль в 1С") |
| Listings mentioning 1С-Битрикс (CMS, not 1C) | 1 (`/5587`) |
| Current 1C demand | 0 — **no posts since 2025-02-28** |

### 4.6 `freelancer_1C` — not measurable

The group describes itself as "Группа для публикации разовых 1С задач", submissions via `@FL1Cbot`, 18 232 members and 2 297 online at probe time — the highest engagement signal of the six. But there is **no public HTML representation**, so no publication could be inspected, counted or scored. Potential is high; evidence is zero.

---

## 5. Commercial metrics

| Metric | distantwork_ru | freelance_1c_updates | ad_unions | digitaltender | freelansim_ru | freelancer_1C |
| --- | --- | --- | --- | --- | --- | --- |
| Publications inspected | 50 | 50 | 50 | 50 | 50 digests (357 listings) | 0 |
| Actual 1C customer orders | 42 | 42 | 0 (2 adjacent) | 0 | 0 | n/a |
| 1C consultations | 6 | 5 | 0 | 0 | 0 | n/a |
| Employment vacancies | 1 | 0 | 0 | 48 | 0 | n/a |
| Service ads / announcements | 0 | 0 | 10 | 0 | 0 | n/a |
| Irrelevant / unknown | 1 | 3 | 40 | 2 | 357 | n/a |
| Duplicate publications | 0 | 3 | 0 | 1 | 0 | n/a |
| With identifiable contact | 0 | 50 (links) | 10 | 0 | 50 (links) | n/a |
| With a budget | 14 (28 %) | 6 (12 %) | 43 (86 %) | 20 (40 %) | 50 (all digests) | n/a |
| With technical description | 0 | 34 (68 %) | 47 (94 %) | 43 (86 %) | 50 | n/a |
| New relevant orders in window | 48 | 47 | 2 | 0 | 0 | n/a |
| Commercially relevant share | **96 %** | **94 %** | **4 %** | **0 %** | **0.3 %** | n/a |

Subscriber count is not a quality signal here: 21 550-subscriber `digitaltender` delivered zero 1C orders, while the 438-subscriber `freelance_1c_updates` delivered 47.

---

## 6. Representative publications

Verified as present in the public preview at probe time:

- `https://t.me/distantwork_ru/2748` — "Разработчик 1С (БП КОРП / УТ 11.5 / ЗУП 3.1): автоматизация бухгалтерии. ИП", budget 300 000 RUB.
- `https://t.me/distantwork_ru/2741` — "обработчик автоматического начисления процентов по займам / доработка обработчика", budget 20 000 RUB.
- `https://t.me/distantwork_ru/2752` — "Перенос из УПП 3.1 в ЗУП 3.1 Корп. 700 человек", latest post of the source.
- `https://t.me/distantwork_ru/2744` — "Консультация по комплексной автоматизации" (consultation, price by estimate).
- `https://t.me/freelance_1c_updates/22693` — ERP modelling/implementation, consultant+developer, work by contract against requests.
- `https://t.me/freelance_1c_updates/22698` — "1С:Кабинет сотрудника", bank sector, budget 120 000 RUB (duplicated as `/22699`).
- `https://t.me/freelance_1c_updates/22667` — УНФ 3.0 full marking cycle for lighting (Честный знак), detailed scope.
- `https://t.me/freelance_1c_updates/22681` — mirrored fl.ru task: Retail 2.3 database will not start.
- `https://t.me/ad_unions/5901` — B2B customer cabinet, "особый акцент — интеграция с 1С".
- `https://t.me/ad_unions/5909` — multibrand site, "нужны кейсы… с опытом сложных интеграций с 1С".
- `https://t.me/ad_unions/5946` — announcement that the channel is pausing its publication flow.
- `https://t.me/digitaltender/5605`, `/5646` — SMM/targetolog vacancies (representative of the whole sample).
- `https://t.me/freelansim_ru/5624` — last publication, 2025-02-28.
- `https://t.me/freelancer_1C` — landing page only; no publications exposed.

---

## 7. Technical limitations

1. **Groups have no preview.** Only channels can be read via `/s/`; `freelancer_1C` is a group. A bot added to the group, or a user account, would be required — both outside this task and both subject to section 3.
2. **Single-post pages are walled.** Only `og:description` (truncated) is available; per-post verification must go through the listing page.
3. **Deleted and hidden posts create ID gaps** (22 of 42 IDs in the newest `digitaltender` page), so preview-derived counts undercount history and cannot serve as an archive.
4. **Unrenderable content.** Some posts (`text_not_supported_wrap`) carry no extractable text.
5. **No media text.** Photo/video-only posts yield nothing; OCR is out of scope.
6. **Text is often a teaser.** `distantwork_ru` publishes only a title and a link; the real brief lives on infostart. `freelance_1c_updates` mirrors 1clancer/fl.ru and inherits their duplication (3 of 50 in the sample).
7. **Rate behaviour is unverified beyond this volume.** ~20 requests at ~1/s caused no throttling, but sustained polling has not been tested and must not be assumed safe.
8. **`telegra.ph` is unreachable from this network**, so the `freelancer_1C` rule page could not be read.
9. **No authenticated fallback exists by design.** If a source closes its preview, the collector loses it entirely.

---

## 8. Reliability scores

Rubric (0–100): relevance of content to 1C commercial demand 60, activity/freshness 15, data completeness 10, HTTP access stability 10, commercial detail (budget/contact) 5. **The scores are an expert estimate, not a measured quantity**; the inputs behind them are in sections 2, 4 and 5.

| Source | Relevance | Activity | Completeness | Access | Detail | **Score** | Band |
| --- | --- | --- | --- | --- | --- | --- | --- |
| freelance_1c_updates | 56 | 15 | 9 | 10 | 4 | **91** | CORE |
| distantwork_ru | 58 | 14 | 5 | 10 | 4 | **87** | CORE |
| digitaltender | 0 | 13 | 9 | 10 | 2 | **34** | LOW_VALUE |
| ad_unions | 2 | 6 | 9 | 10 | 4 | **31** | LOW_VALUE |
| freelansim_ru | 0 | 1 | 8 | 10 | 1 | **18** | LOW_VALUE |
| freelancer_1C | — | — | — | 0 | — | **n/a** | NOT_HTTP_ACCESSIBLE |

Reasoning per source:

- **`freelance_1c_updates` — 91.** Highest volume of genuine 1C demand (4.2 posts/day), freshest post (same day), richest text, every post links to the original task. Loses points for 6 % duplication and only 12 % explicit budgets. It is an aggregator, so its value is partly a mirror of 1clancer.ru and fl.ru.
- **`distantwork_ru` — 87.** The purest 1C feed (96 % relevant, zero duplicates, 28 % budgets). Loses points because the preview carries no technical description and no contact — a Radar lead built from it would be a title, a budget and a link to infostart.
- **`digitaltender` — 34.** Active and well-formed, but zero 1C content in 50 posts; large audience is irrelevant to this niche.
- **`ad_unions` — 31.** High-quality client requests with budgets, but for websites/CRM; 1C appears only as an integration clause. Channel explicitly paused on 2026-10-15.
- **`freelansim_ru` — 18.** Digest format, generic IT, one 1C listing in 357, no posts for 21 months.
- **`freelancer_1C` — n/a.** The most promising audience (18 232 members, dedicated 1C group) is precisely the one with no public HTTP surface.

**Final ranking:** 1) `freelance_1c_updates`, 2) `distantwork_ru`, 3) `digitaltender`, 4) `ad_unions`, 5) `freelansim_ru`, 6) `freelancer_1C` (excluded from HTTP collection; ranked last only because it yields nothing).

---

## 9. Final decision

**Pilot (2 sources):** `freelance_1c_updates` and `distantwork_ru`. Together they produced 95 relevant 1C publications in 12 and 32 days respectively, with 20 explicit budgets and full links to originals. That is enough to test whether Telegram adds leads Radar does not already see on 1clancer/fl.ru/infostart.

**Exclude:**
- `freelansim_ru` — no publications since 2025-02-28.
- `digitaltender` — 0/50 1C publications; the audience is marketing/design.
- `freelancer_1C` — no public HTTP representation; would require a bot in the group or an account, plus owner permission.

**Watchlist, not pilot:** `ad_unions` — revisit only if the channel resumes its flow and if 1C-specific requests appear; its value today is 4 % relevance.

**Different access method or explicit permission required:**
- `freelancer_1C` — bot/account access plus the group's rules (unread, `telegra.ph` unreachable here).
- **All sources** — Telegram's Content Licensing Terms prohibit scraping/aggregation and AI use without per-user consent. Written permission from each channel owner, or a licensed route, is a precondition for any production collector. Until then Radar should keep Telegram leads manual-only, as the code already does (`radar/settings.py:22–24`).

**Is public HTTP collection technically viable?** Yes for channels: `/s/<name>` + `?before=<id>` gives text, timestamps, IDs, views, permalinks and links without authentication, at ~1 request per second, 20 posts per page. It is viable for a **daily incremental poll of a handful of channels**, not for archival or historical backfill.

**Is expanding the pool worthwhile?** Not yet. Five of six named sources collapsed to two usable ones, and both usable ones are mirrors of platforms Radar can address directly. The next step is a legal/consent decision and a two-source pilot, not a 50–100-source sweep. A larger pool would mostly add general-freelance noise of the `digitaltender`/`ad_unions` type.

**Recommended next step (not performed here):** ask each of the two pilot channel owners for written permission covering automated retrieval and AI-assisted qualification of their posts; in parallel, compare one week of their publications against Radar's existing fl.ru / 1clancer / infostart coverage to measure the real marginal value before writing any collector.

---

## 10. Verified facts vs estimates

**Verified by measurement (this probe):** HTTP status codes, response times, page sizes, subscriber counters, presence/absence of message widgets, pagination behaviour, message IDs, timestamps, views, link targets, text extraction, ID gaps, post counts and dates, keyword/content classification of the inspected sample, repo facts about Telegram handling in `radar/`.

**Verified from primary documents:** Telegram Content Licensing Terms and Telegram API Terms wording (fetched 2026-11-21); `t.me/robots.txt` → 404; `telegra.ph` DNS failure on this network.

**Estimates / judgement:** all reliability scores and their weights; the "commercial relevance" percentages are sample-based (50 posts per source) and not a census; posting frequency is derived from the sampled window and will vary; the claim that a source is "dead" is based on the absence of posts in the public preview since the stated date, not on the channel owner's statement; potential value of `freelancer_1C` is inferred from its description and member count, not from inspected content.

**Not established:** whether any channel owner consents to automated collection or AI processing; whether Telegram would object in practice; whether `freelance_1c_updates`/`distantwork_ru` add leads that Radar does not already obtain from 1clancer.ru, fl.ru and infostart.ru; the content of `freelancer_1C` rules; behaviour under sustained polling.
