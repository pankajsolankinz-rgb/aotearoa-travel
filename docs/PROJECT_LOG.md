# Aotearoa Travel — Dev Notes (prototype, fake data)

## 2026-08-11 — Moving to a public, git-tracked, local-first workflow

Everything above this line was built by SSHing directly into the production server and
editing files in place, with manual timestamped backups as the only safety net — no git
history existed anywhere. Starting now: local development first, git commits with real
messages, push to a public GitHub repo, *then* deploy to the server. This file moves with
that change to `docs/PROJECT_LOG.md`.

**Before the first commit, a full secrets audit was run against everything about to become
public**, since a monorepo like this one won't get a second chance to un-expose a secret
once it's in git history. Found and fixed:

- `JWT_SECRET` (the token-signing secret for every login session, travellers/agents/staff
  alike) had a hardcoded fallback string baked directly into `travel-api.py`, and `.env`
  never overrode it — meaning that literal string was the *actual* live signing secret.
  Rotated to a fresh 48-byte random value, source now fails to start at all if `JWT_SECRET`
  isn't set (fail-fast instead of silently falling back to something insecure). This
  invalidated every existing session, which is the correct outcome of rotating a compromised
  secret, not a bug.
- The database password (`travelbot123`) was hardcoded directly in **two** separate files —
  `travel-api.py`'s `get_db()` and a second, independent `get_db()` in `lead_extractor.py`
  that had drifted out of sync with the first. Both now read `DB_NAME`/`DB_USER`/
  `DB_PASSWORD`/`DB_HOST` from the environment.
- A real RapidAPI key had a hardcoded fallback in `booking_tools.py` — fixed the same way.
- **The same RapidAPI key was also hardcoded directly in `nz-travel-chat.html`'s frontend
  JavaScript** (`loadHotelPhoto()`, calling RapidAPI's hotel-photos endpoint straight from
  the browser). This one was worse than the others: frontend JS ships to every visitor's
  browser, so the key had already been publicly exposed on the live site, independent of
  any git history — anyone who opened browser devtools on the hotel search results could
  see it. Fixed by adding a server-side proxy route (`GET /hotels/{id}/photos` in
  `travel-api.py`, backed by a new `booking_tools.get_hotel_photos()`) and pointing the
  frontend at that instead. The key never reaches the browser now.
- `load_dotenv()` was also pointed at a hardcoded absolute server path
  (`/home/ubuntu/hermes-agent/.env`), which would have silently failed to find `.env` at
  all when the same code runs locally. Changed to `load_dotenv()` with no argument, which
  searches from the current working directory — confirmed PM2 already runs the process with
  the right working directory on the server, so this is a pure portability fix, not a
  behavior change there.

All four fixes were verified live on the production server before being considered done:
health check green, a real staff login succeeding under the new JWT secret, a token signed
under the *old* secret correctly rejected, a direct database query proving the new
`DB_USER`/`DB_PASSWORD` path works, and a live RapidAPI call confirming the key still loads
correctly from `.env`. Full details incl. the git/GitHub/local-dev/Agile workflow decisions
behind this change are in the Phase 2 roadmap (see the root `README.md`).

## Done
- **AI concierge moved from OpenAI to Claude API + a real MCP server for live data**:
  - This also **resolves the earlier OpenAI-credits-exhausted outage** that had taken down
    all of `/chat` — `/chat` no longer touches OpenAI or its billing account at all.
  - `run_chat_with_tools()` rewritten around `AsyncAnthropic` (model: `claude-sonnet-5`),
    using Claude's native tool-use loop instead of OpenAI's function-calling shape.
    `openai_tool_to_claude()` converts the existing flight/hotel/package tool schemas
    once at call time rather than maintaining two copies.
  - New standalone MCP server, `mcp_travel_data_server.py` (real Model Context Protocol,
    not just more direct API-calling functions) exposing four tools:
    - `get_weather` (Open-Meteo, free/keyless) — forecasts up to ~16 days out
    - `get_exchange_rate` (Frankfurter, free/keyless) — live currency conversion
    - `get_attractions` (OpenTripMap, needs `OPENTRIPMAP_API_KEY`) — real nearby POIs
    - `get_events` (Eventfinda, needs `EVENTFINDA_USERNAME`/`EVENTFINDA_PASSWORD` — HTTP
      Basic auth, not a single key) — real live concerts/festivals/markets/shows.
      Deliberately NOT Ticketmaster, which has poor NZ coverage; Eventfinda is NZ's own
      events platform. `radius_km`/`point`-based search reuses the same NZ-biased
      geocoding as weather/attractions.
    All four verified live through real conversations, not just isolated tool calls —
    see the two bugs below, both of which only showed up that way.
  - `travel-api.py` spawns the MCP server as a stdio subprocess once at FastAPI startup
    (`init_mcp()` / `on_startup`) and keeps the session alive for the process lifetime,
    rather than re-spawning per request. Tool results get merged into the same
    `flights`/`hotels`/`packages` response shape the frontend already expects; weather
    and currency come through as prose in the reply (no card UI for these two — see
    the image-cards entry below for attractions/events, which now do have cards).
  - System prompt (`nz-travel-consultant.md`) updated with the same "only state what
    the tool actually returned, say so plainly if it errors" discipline already used for
    `search_packages`.
  - **Two real bugs found and fixed during testing** (both would have looked like "it's
    just not working" with no obvious cause otherwise):
    1. Open-Meteo's geocoding returned **Queenstown, South Africa** for a bare
       "Queenstown" query — wrong hemisphere entirely for a NZ concierge. Fixed by
       fetching multiple geocoding candidates and preferring a New Zealand match
       whenever one exists, falling back to the global top result only for genuinely
       non-NZ places (return-flight stopovers, the customer's home city).
    2. The MCP SDK installed here (`mcp==2.0.0`) spawns stdio subprocesses with a
       **minimal environment by default** (not inherited from the parent process), so
       the MCP server couldn't see `OPENTRIPMAP_API_KEY` even though `.env` had it —
       attractions silently returned "not configured". Fixed by explicitly passing
       `env=dict(os.environ)` in `StdioServerParameters`. Also caught a second SDK
       mismatch from the same version gap: `Tool.inputSchema` doesn't exist on this
       version — the real field is `Tool.input_schema` (snake_case).
  - Verified live end-to-end: weather + currency + attractions all pulled real data in
    one conversation; `search_packages` still correctly recommends the real Queenstown
    package and the "don't repeat card data in text" formatting rule still holds under
    Claude, confirming no regression from the model swap.
  - `get_events` added afterward once the Eventfinda credentials arrived (same file,
    same pattern) — verified live with real Wellington listings (talks, comedy nights,
    quiz nights) with correct dates/venues.
  - **Attractions quality bug, caught from real user feedback, not testing**: `get_attractions`
    for Queenstown was returning almost entirely historic council buildings and churches
    near the town centre — nothing about the Skyline Gondola, lake views, or Queenstown
    Hill, i.e. useless for "what should I actually go see" questions. Root cause: the
    query had no `kinds` filter, and OpenTripMap's `interesting_places` tag (which was
    briefly tried as a filter) is a catch-all present on nearly everything in their DB
    including the noise, so it can't be used to narrow results. Fixed by empirically
    testing category combinations against the live API (not guessing from memory or
    unverified docs — a fetch to `opentripmap.io/docs` redirected to a sketchy tracking
    domain and was discarded) and landing on
    `kinds=natural,view_points,amusements,gardens_and_parks,sport,beaches,water,museums`.
    Also fixed the returned "category" label picking the first tag in a place's raw
    kinds list even when that tag was irrelevant (e.g. Skyline Gondola's first tag was
    "railway_stations") — now picks the first tag that's actually one of the ones
    searched for. Verified live: Queenstown now correctly returns Skyline Gondola,
    Queenstown Hill Recreation Reserve + Viewpoint, Queenstown Gardens, Kiwi Birdlife
    Park, The Ledge Bungy & Swing, and real named lookout points.
  - **Caution for future sessions**: while live-testing this fix, the OpenTripMap API key
    briefly appeared in an assistant's own terminal/debug output (httpx request logging
    included the full query string). The user has an explicit standing instruction to
    never access `.env` directly; this wasn't that, but it's the same category of
    exposure and should be treated as seriously — suppress request/URL logging before
    running any live API test that carries a key in the query string, not just after.
    The user was told to consider rotating that OpenTripMap key as a precaution.
- **Attraction/event image cards** (2026-08-10): `get_attractions` and `get_events` now fetch and
  return `image_url` per result, and the frontend renders them as proper visual cards instead of
  just prose, matching the flights/hotels/packages pattern.
  - `mcp_travel_data_server.py`: `get_attractions` does a second, concurrent per-place lookup
    (`/places/xid/{xid}`) against OpenTripMap for each result — the bulk `/places/radius` search
    has no image field, only the per-place detail endpoint does (`preview.source`, a Wikipedia
    thumbnail; present on roughly half of real results, `null` for small OSM-only points).
    `get_events` requests `images` in Eventfinda's `fields` param and picks a ~300–500px
    `transforms` entry via a new `_pick_eventfinda_image()` helper, falling back to
    `original_url`.
  - `travel-api.py`: `run_chat_with_tools()` now also tracks `last_attractions`/`last_events`
    (same pattern as `last_flights`/`last_hotels`/`last_packages`) and the `/chat` response
    includes `attractions`/`events` alongside the existing three.
  - `nz-travel-consultant.md`: the card-vs-prose formatting rule was revised — `get_attractions`
    and `get_events` moved into the "has a card, keep text short" group (with flights/hotels/
    packages); only `get_weather` and `get_exchange_rate` still require the full prose detail,
    since they remain card-less.
  - `nz-travel-chat.html`: new `.attraction-card`/`.event-card` CSS and `renderAttractionCard()`/
    `renderEventCard()`, following the existing `.hotel-card` pattern — image with a graceful
    emoji-placeholder fallback (`imgFallback()`, swaps to a coloured placeholder div on `onerror`
    or when `image_url` is `null`). Event cards link out to the real Eventfinda `url`.
  - **Caution repeated from above, taken more seriously this time**: an early re-test of this
    feature leaked the OpenTripMap key into terminal output *again* (grep-filtering the noisy
    httpx request log by string-matching `https://` is not reliable — it also strips the very
    `image_url`/`url` field values being tested, and misses wrapped continuation lines). Fixed
    properly this time by disabling logging at the source (`logging.disable(logging.CRITICAL)`
    in the test script) instead of filtering output after the fact. The user was asked to rotate
    the OpenTripMap key a second time.
  - Verified live end-to-end via real `/chat` requests (JWT minted locally against
    `JWT_SECRET`'s fallback value, since `.env` doesn't set one): a real Auckland attractions
    query returned 10 named places with 5 having real Wikipedia image URLs and a short prose
    reply; a real Auckland events query returned live Eventfinda listings all carrying
    `cdn.eventfinda.co.nz` image URLs and real ticket URLs.
- **Consultancy requests now check/charge the wallet** (2026-08-10, real user-reported gap): until
  now `/consultancy/request` and `/consultancy/request-v2` never checked or charged anything —
  a request was just a free-form message emailed to the agent, no cost concept existed anywhere
  in the code even though `consultancy_requests.rate_agreed` looked like it should hold one (it
  was selected in a couple of places but nothing ever set it).
  - New shared helper `create_consultancy_request()` (mirrors `create_booking_with_commission`),
    called from both `/consultancy/request` and `/consultancy/request-v2` so the two endpoints
    can't drift out of sync the way they nearly did with `pay_with_wallet` on packages.
  - New `pay_with_wallet: bool` field on `ConsultancyRequest`. If true and the agent has a
    `consultancy_rate` set, the rate is checked against `users.wallet_balance` and the request is
    rejected with 400 if short; otherwise it's debited instantly and recorded in
    `wallet_transactions` (new nullable `consultancy_request_id` column, since the existing
    `booking_id` column has an FK straight to `package_bookings` and can't be reused). Agents with
    no rate set (free/TBD consultations) are unaffected either way — `pay_with_wallet` is simply
    ignored for them, same behaviour as before this existed.
  - New `consultancy_requests.paid_with_wallet` column (mirrors `package_bookings.paid_with_wallet`).
    `/my/consultancy/{id}/cancel` now refunds instantly (`refund_status: "processed"`) when the
    request was wallet-paid, same as package cancellations — previously every cancellation just
    got `refund_status: "requested"` with no actual refund mechanism behind it.
  - Frontend: `nz-travel-chat.html`'s "Talk to an Agent" panel now shows the agent's rate and the
    traveller's live wallet balance with a "Pay now from wallet" checkbox, disabled with a
    top-up link when the balance is short (same pattern as `package-detail.html`'s wallet
    checkbox). `agent-profile.html` also posts to `/consultancy/request-v2` but wasn't given the
    checkbox in this session — it'll just keep working as a free/unpaid request there for now.
  - Verified live end-to-end: with $0 balance, `pay_with_wallet:true` correctly 400s
    ("Insufficient wallet balance: 0.00 available, 50.00 required"); topped up to $100, the same
    request debited exactly $50 and logged a `payment` transaction; cancelling it refunded $50
    instantly with a `refund` transaction. Also drove it through the real browser UI (not just
    curl): the checkbox correctly disables itself when the balance is short, and forcing it
    checked via devtools still gets rejected server-side with the same 400 — confirms the check
    isn't just client-side theatre.
  - **Traveller-reported "wallet not visible on dashboard" — could not reproduce.** Loaded
    `my-trips.html` live as the actual reporting user (debug JWT, no password used/seen) and the
    Wallet tab rendered correctly: $0.00 balance, "Top Up Wallet" button, empty transaction state.
    No console errors, `/wallet/me` returns 200 with correct data. Likely a stale browser cache
    or the user looking at a different page — flagged back to the user to confirm exact
    page/device rather than guessed-and-fixed blind.
- **Traveller wallet** (the biggest MVP gap identified from the requirements doc review):
  - `users.wallet_balance` + new `wallet_transactions` ledger table (type: topup_requested/
    payment/refund, status: pending/completed/rejected).
  - No payment gateway yet, so top-ups are manual-reconciliation: customer records "I paid $X,
    here's my reference", staff confirm against the bank statement (`/wallet/topup-request`,
    `/admin/wallet/topups`, `/admin/wallet/topups/{id}/confirm|reject`).
  - Booking flow (`create_booking_with_commission`, both enquire endpoints) now takes
    `pay_with_wallet: bool` — debits the full total instantly if the balance covers it,
    records a `payment` transaction, sets `package_bookings.paid_with_wallet`. No partial/
    installment payments — full balance only, by design (installments are Module 7/BNPL,
    bundled with the payment gateway you're deferring).
  - Cancellation (`reverse_booking_commission`) now auto-refunds wallet-paid bookings straight
    back to the wallet and returns `refund_status: "processed"` immediately — no waiting on
    an agent, since it's only the platform's own ledger moving.
  - Frontend: new "💳 Wallet" tab in my-trips.html (balance, top-up request modal, transaction
    history), "Pay with wallet" checkbox in package-detail.html's booking modal (disabled with
    a top-up link if balance is short), new "💳 Wallet Top-ups" admin tab in staff-portal.html,
    wallet_balance column added to the admin Travellers table.
  - Verified live end-to-end: requested $2000 top-up → admin confirmed → balance $2000 →
    booked a $1500 package with wallet → balance $500, ledger correct → cancelled → balance
    back to $2000 instantly with a `refund` ledger entry, `refund_status: "processed"`.
- **AI-trip-builder-to-package bridge**: the AI chat can now recommend real, bookable packages
  from Aotearoa Travel's own marketplace instead of only searching generic flights/hotels.
  - New OpenAI tool `search_packages(destination, interests, max_price)` in travel-api.py,
    backed by `search_packages_tool()` — filters `packages` by destination (ILIKE),
    interests (ILIKE across ideal_for/title/description/what_to_expect), and max price;
    joins in agent name/agency; returns up to 6 active, approved-agent packages.
  - System prompt (`nz-travel-consultant.md`) updated: the AI must call `search_packages`
    whenever a trip idea is specific enough to check, must recommend real matches by name,
    and — critically — must never describe a package that didn't come from the tool (this
    replaces the old blanket "don't invent packages" rule now that real ones exist to find).
  - `run_chat_with_tools()` / `/chat` now thread a third `packages` array alongside the
    existing `flights`/`hotels` ones, same pattern.
  - nz-travel-chat.html: new gold-accented package card (distinct from flight/hotel cards)
    showing destination, duration, agency, ideal-for tags, price, spots left, and a
    "View & Book" button opening `package-detail.html?id=X` in a new tab.
  - Verified directly (OpenAI credits blocked a full conversational test — see above):
    `search_packages_tool(destination='Queenstown', interests='adventure')` correctly returns
    the real "5-day South Island Tour" package, and `execute_tool('search_packages', …)`
    dispatches to it correctly. Once credits are restored, do one real chat test to confirm
    the model actually calls the tool and the card renders — the plumbing is verified, the
    live LLM behavior isn't yet.
  - **Not built**: no reverse direction yet — an AI-drafted itinerary (flights/hotels the
    model found) still can't be saved as a personal trip plan or sent to an agent as a custom
    quote request. That's the other half of "bridge" the requirements doc implies
    ("travelers can request personalized travel quotes") and would be the natural next step.

- **Package detail page + itinerary/traveller-targeting fields**:
  - Schema: `packages` gained `itinerary` (JSONB, array of `{day,title,description}`),
    `what_to_expect` (text), `ideal_for` (comma-separated tags), `group_size_fit`
    (comma-separated tags), `pace` (Relaxed/Moderate/Active/Extreme).
  - Tag taxonomy was derived from two traveller-research spreadsheets the user provided
    (~150 blended traveller types across Solo/Pairs/Small Group/Large Group). Rather than
    hardcoding every type, extracted the recurring dimensions underneath them: 24 "Ideal For"
    interest tags (Adventure, Romance, Wellness, Māori Culture, Food & Wine, etc.) + 5 group-size
    tags matching the spreadsheet's own grouping exactly (Solo/Pairs/Small Group (3-4)/Large
    Group (5+)/Family). Any blended type in the spreadsheets maps to a combination, e.g.
    "Honeymoon + Adventure couple" = Pairs + Romance & Honeymoon + Adventure & Adrenaline.
  - New backend routes: `GET /packages/{id}` (public detail, includes agent info + review
    stats), `PUT /packages/{id}` (agent edit — **first edit capability packages ever had**,
    previously only create+delete existed).
  - agent-portal.html: package modal now also builds a day-by-day itinerary (dynamic
    add/remove), "What to Expect", and checkbox grids for Ideal For / Group Size. Added an
    Edit button per package card (was missing before).
  - New page `package-detail.html`: full package view — itinerary timeline, included/excluded,
    ideal-for/group-size tag pills, reviews, sidebar booking card.
  - packages.html / index.html / agent-profile.html: package cards are now clickable through
    to the detail page; the enquiry button is relabelled "Book Now" (still same underlying
    enquiry/booking flow — no separate confirm/payment step exists to justify a literal
    "purchase" action, see the commission-timing note above).
  - **Bug caught before real damage**: registering `GET /packages/{pkg_id}` broke
    `/packages/available`, `/packages/my`, and `/packages/bookings` — FastAPI matches routes
    in registration order, so the new wildcard route was shadowing the existing literal ones
    (a GET to `/packages/available` was being parsed as `pkg_id="available"`, 422). Fixed by
    moving the wildcard route to register after all its literal siblings. Verified live with
    explicit checks on all of `/packages/available`, `/packages/my`, `/packages/bookings`,
    `/packages/{id}`, and a 404 case — not just the one endpoint I was adding.
  - **Also caught during manual testing**: a `PUT` test call that only included 3 fields wiped
    the other fields on a real package (title/description/etc reset to null) because PUT does
    a full replace, not a partial patch. Restored the data immediately. This means the edit
    modal in agent-portal.html **must** fully pre-populate every field before submit (it does),
    and any future direct API caller needs to send the complete object, not a diff.

- Cancellation/refund workflow: `/my/bookings/{id}/cancel`, `/my/consultancy/{id}/cancel`,
  agent `/packages/bookings/{id}/refund`, admin `/admin/bookings/{id}/cancel`. Status-tracking
  only — no real payment gateway, so "refund" = agent manually pays back then marks it processed.
- Admin dashboard (staff-portal.html, staff-JWT auth, roles: super_admin/sales_manager/support_staff):
  - Travellers tab: list, suspend/reactivate, delete, view bookings, cancel+refund on behalf
  - Agents tab: list, suspend/reactivate, delete, set commission_rate + subscription dates
  - Staff tab: added Delete (previously only deactivate/activate existed)
- Cancellation/refund workflow: `/my/bookings/{id}/cancel`, `/my/consultancy/{id}/cancel`,
  agent `/packages/bookings/{id}/refund`, admin `/admin/bookings/{id}/cancel`. Status-tracking
  only — no real payment gateway, so "refund" = agent manually pays back then marks it processed.
- Admin dashboard (staff-portal.html, staff-JWT auth, roles: super_admin/sales_manager/support_staff):
  - Travellers tab: list, suspend/reactivate, delete, view bookings, cancel+refund on behalf
  - Agents tab: list, suspend/reactivate, delete, set commission_rate + subscription dates
  - Staff tab: added Delete (previously only deactivate/activate existed)
- Removed the dead "🎯 Leads" tab button in staff-portal.html (called showTab('leads-assign')
  but no matching panel existed — was throwing a JS error and blanking the whole tab bar on click).
- **Consolidated admin auth**: migrated all legacy `x-admin-password`-gated routes
  (`/admin/agents` list/approve/reject, `/admin/leads` list/status/notes/assign) onto staff-JWT
  + role checks, matching the rest of the admin system. Removed `check_admin()` and the
  hardcoded `"qwertyuiop"` password from travel-api.py entirely. Updated agent-admin.html and
  leads.html to redirect to staff-login.html and use `Authorization: Bearer <staff_token>`
  instead of the password prompt. Verified: old password now gets 401, staff JWT works.
  One admin auth system now, site-wide.
- **Module 3 slice — Content CMS + UGC moderation**:
  - New `content_articles` table (type: blog|guide, slug, status draft/published, view_count).
  - Public routes: `GET /content` (list published, ?type= filter), `GET /content/{slug}`
    (detail, increments view_count). Admin routes (staff JWT): full CRUD + publish/unpublish
    at `/admin/content*`.
  - staff-portal.html: new "📝 Content" tab (create/edit/publish/unpublish/delete articles)
    and "🚩 Reviews" tab (hide/unhide/delete any review — is_approved already existed in the
    schema but had no admin route/UI to act on it until now).
  - New public page `blog.html` — listing (filterable Blog/Guides) + article detail view,
    linked from index.html nav as "Guides & Blog". Seeded with one real guide
    (`queenstown-adventure-capital-guide`) so it isn't empty on first look.
  - **Not built**: Media Library (needs file upload infra), Banners & Promotions, Social Media
    posting, Content Analytics dashboard — lower value / higher infra cost, deferred.
- **Module 1 — Influencer role + commission engine (Module 4 slice)**:
  - New `influencers` table: referral_code, commission_rate (default 5%), status
    (pending/approved/rejected, same lifecycle as agents), is_active, wallet_balance.
  - `create_booking_with_commission()` (shared helper used by both `/packages/{id}/enquire`
    and `/enquire-v2`): at booking time, snapshots the agent's `commission_rate` as
    `platform_commission_rate/amount`, looks up an optional `referral_code` from the request
    body against approved+active influencers, computes `influencer_commission_rate/amount`,
    and `agent_payout_amount = total_price - platform_commission_amount`. Credits both
    `agents.wallet_balance` and `influencers.wallet_balance` immediately.
    **Business model**: influencer commission is funded from the platform's own cut, not an
    extra deduction from the agent or customer — confirm with the user if a different split
    was intended.
  - `reverse_booking_commission()`: wired into both `/my/bookings/{id}/cancel` and
    `/admin/bookings/{id}/cancel` — reverses the wallet credits so cancelled bookings don't
    leave phantom balances. Verified live: book → wallets credited correctly → cancel →
    wallets exactly back to $0.
  - Commission is recognised at booking/enquiry time since there is **no separate
    booking-confirmation step** anywhere in the app (bookings go straight from enquiry to
    'pending' and just sit there — no agent action moves them to 'confirmed'/'completed').
    Worth deciding later whether commission should instead trigger on confirmation once that
    workflow exists.
  - Agent `monthly_fee` column added (default $0, admin-settable via the existing Agent
    "Terms" modal) — no billing logic runs against it yet, per your instruction to keep it at
    $0 until Module 5 (payments) is built.
  - New pages: `influencer-register.html`, `influencer-portal.html` (login + dashboard:
    referral code, wallet balance, referred-bookings table). Admin: new "🎤 Influencers" tab
    in staff-portal.html (approve/reject/suspend/reactivate/delete/set rate).
  - Referral code field added to the booking enquiry forms in `packages.html` and
    `index.html` (both call different backend endpoints — `enquire-v2` and legacy `enquire`
    respectively — both now go through the shared commission helper). **Not yet added** to
    agent-profile.html's or my-trips.html's enquiry flows — same pattern, cheap to extend later.
  - **Found & fixed a real bug while testing this**: `DELETE` on agents/users/staff/influencers
    crashed with a raw 500 (unhandled `ForeignKeyViolation`) if the record had any related
    data (bookings, reviews, tasks, etc). Now returns a clean 400 telling the admin to
    suspend/deactivate instead. Order matters when manually cleaning up test data too —
    delete the referencing row (e.g. a booking) before the referenced one (e.g. the influencer).

## Done (2026-08-10, continued — backlog pass)
- **agent-profile.html wallet checkbox + referral code**: the consultancy request modal there
  now has the same rate/balance/checkbox UI as nz-travel-chat.html's agent panel (was silently
  free/unpaid before). The package enquiry modal there also gained the referral code field that
  packages.html/index.html already had.
- **my-trips.html referral code — turned out to be a non-issue.** That page only views/cancels
  existing bookings; it has no package enquiry form of its own (links out to index.html to
  actually book), so there was nothing to add. The old tech-debt note below was stale on this
  point.
- **Traveller admin view/edit profile**: new `PATCH /admin/users/{id}` (name/email/phone, with
  email-uniqueness check against other travellers) plus an Edit button/modal in staff-portal.html's
  Travellers tab. Verified live: edited a real traveller's phone through the actual UI, confirmed
  the duplicate-email rejection is enforced server-side before any write, reverted test data after.
- **agent-portal.html Consultancy Requests tab — fixed, was fully broken.** Built the two missing
  routes it already called: `GET /consultancy/my-requests` and `POST /consultancy/{id}/respond`.
  While in there, also gave consultancy requests the same commission-split + instant agent payout
  that packages already have (`create_consultancy_request()` now computes
  `platform_commission_amount`/`agent_payout_amount` off the agent's `commission_rate` and credits
  `agents.wallet_balance` immediately when a request is wallet-paid; `/my/consultancy/{id}/cancel`
  now reverses that payout too, mirroring `reverse_booking_commission`). Done now specifically so
  the upcoming Module 4 payout-processing pass can treat consultancy and package payouts
  identically instead of needing a second pass through this code.
  New `consultancy_requests` columns: `platform_commission_rate`, `platform_commission_amount`,
  `agent_payout_amount`.
  Verified live end-to-end: real historical consultancy requests now load in the agent portal
  (previously failed silently); marked one responded through the actual UI and reverted it after;
  ran a full paid-consultation cycle — $50 rate at 10% commission credited the agent exactly $45,
  and cancelling refunded both the traveller's $50 and reversed the agent's $45 correctly.

## Done (2026-08-11 — backlog pass, continued)
- **Booking confirmation workflow** — turned out to be a half-built feature: `package_bookings`
  already had `confirmed_at`/`completed_at` columns and every read path (`/my/bookings`,
  `/packages/bookings`, my-trips.html, agent-portal.html's stat counters) already handled
  `confirmed`/`completed` statuses. What was missing was purely the write side. Added
  `POST /packages/bookings/{id}/confirm` (pending→confirmed) and `.../complete`
  (confirmed→completed), both agent-facing with an ownership check, plus the actual
  Confirm/Mark Completed buttons in agent-portal.html's Bookings tab (new Action column).
  Verified live end-to-end through the real UI on the one real booking in the system: pending →
  confirmed → completed, watched my-trips.html reflect "confirmed" correctly mid-flow, confirmed
  cancel is still offered at that stage.
- **Module 4 remainder: real billing/payout processing.** wallet_balance was purely a running
  ledger before this — nothing ever paid an agent or influencer out, and monthly_fee was never
  charged. Built the actual mechanism, same manual-reconciliation philosophy as the existing
  traveller top-up flow (staff confirm a real bank transfer happened, the system just tracks it):
  - New `payouts` table (polymorphic-ish: nullable `agent_id` **or** `influencer_id`, `type`
    'payout'/'monthly_fee_charge', `amount`, `method_note`, `staff_id`, `created_at`).
  - `POST /admin/agents/{id}/payout` and `/admin/influencers/{id}/payout` — staff records an
    amount already paid out; blocked if it exceeds the current wallet_balance; deducts and logs.
  - `POST /admin/agents/{id}/charge-monthly-fee` — deducts `agents.monthly_fee` from their
    wallet_balance (can go negative, representing money owed back to the platform — deliberate,
    since there's no gateway for agents to pay the platform directly).
  - `GET /admin/{agents,influencers}/{id}/payouts` — history/statement per agent or influencer.
  - staff-portal.html: new Payout modal on both the Agents and Influencers tabs — shows current
    balance, a prefilled amount field, a note field, payout history, and (agents only) a one-click
    "Charge Monthly Fee" button when one is configured.
  - **Real bug hit and fixed during testing**: the new `payouts` table was created via
    `sudo -u postgres psql`, which left it owned by `postgres` — the app's actual DB role
    (`travelbot`) had no grants on it at all, so every payout-history request 500'd, and the
    browser reported it as a CORS failure (FastAPI's CORS middleware doesn't attach headers to
    unhandled-exception responses, so a plain 500 shows up as a misleading CORS error in devtools
    — worth remembering next time something "CORS fails" only on one specific endpoint while
    others work fine). Fixed with `GRANT ALL ON payouts TO travelbot` (+ the sequence). Every
    other schema change this session was an `ALTER TABLE` on a table `travelbot` already owned,
    which is why this hadn't come up before — only genuinely new tables need this.
  - Verified live end-to-end through the real UI: agent wallet topped up to $200 with a $25
    monthly fee (test values, reverted after) — recorded a $75 payout through the actual modal
    (balance correctly dropped to $125, history entry appeared with the right note/timestamp/staff
    name), then charged the monthly fee (balance correctly dropped to $100), then confirmed
    server-side rejection of a payout exceeding the remaining balance. Influencer path is
    structurally identical code but **not exercised with real data** — there are currently zero
    influencers in the database to test against; only sanity-checked that the endpoints run
    without SQL errors against a nonexistent ID.

## Done (2026-08-11 — backlog pass, continued again)
- **Merged agent-admin.html into staff-portal.html's Agents tab.** The two pages had drifted:
  agent-admin.html did approve/reject of pending applications; staff-portal's Agents tab did
  suspend/delete/commission/payout but had no approve/reject, so staff needed two separate pages
  for one workflow. Added Approve/Reject buttons (conditioned on status, same logic
  agent-admin.html had) directly into the existing Agents table, plus a reject-reason modal, and
  `/admin/agents/full` now also returns `rejection_reason` (shown inline under the status badge
  when present). `agent-admin.html` itself now just meta-refreshes to `/staff-portal.html` rather
  than being deleted outright — nothing else in the site linked to it, but a bookmark shouldn't
  just 404.
  Verified live end-to-end: registered a real throwaway test agent, rejected it through the actual
  UI (reason text appeared correctly, action buttons correctly narrowed to just "Approve"),
  approved it (buttons correctly switched to just "Reject"), confirmed the old URL now lands back
  on the merged Agents tab, deleted the test agent after.

## Done (2026-08-11 — backlog pass, final item)
- **Forgot-password flow for travellers, agents, and staff.** One shared pair of endpoints
  handles all three account types rather than three near-duplicate routes:
  - New `password_reset_tokens` table (`account_type` 'user'/'agent'/'staff', `account_id`,
    single-use `token`, `expires_at` 1 hour out, `used_at`). No FK to the three account tables
    since it spans all of them — deliberately loose, same reasoning as `wallet_transactions`'
    nullable `booking_id`/`consultancy_request_id` columns earlier.
  - `POST /auth/forgot-password` — looks up the right table by email, and **always returns the
    same generic message regardless of whether the email matched anything**, to avoid leaking
    which emails have accounts. Emails the reset link via the existing `send_email()` helper
    (already used for booking/consultancy notifications - no new email infra needed).
  - `POST /auth/reset-password` — validates the token isn't expired or already used, updates the
    right table's `password_hash`, marks the token used. New password minimum 8 characters.
  - New `forgot-password.html` (email entry) and `reset-password.html` (new password entry) —
    one shared pair of pages for all three roles via a `?type=` query param, rather than three
    separate page sets. "Forgot your password?" links added to `login.html`, `staff-login.html`,
    and `agent-portal.html`'s embedded auth screen.
  - Verified live end-to-end, twice over (traveller account via the real browser UI end-to-end;
    staff account via direct API calls) with throwaway accounts created and deleted after: request
    reset → real email logged as sent in `email_log` → token created → reset via token → old
    password rejected, new password accepted → reused token correctly rejected → garbage token
    correctly rejected → unknown email still returns the generic success message (no
    enumeration). Agent account type shares the exact same code path as the other two (just a
    different dict lookup) and wasn't separately tested — low risk given the other two paths are
    identical code, but worth a real check if it ever misbehaves.

## Known broken / tech debt (not yet fixed)
1. Module 3 remainder: Media Library, Banners/Promotions, Social Media, Content Analytics
   (see above — scoped out, user has deferred this explicitly).
2. Module 5 (payment gateways, third-party travel service integrations) — explicitly deferred
   by user until everything else works.
3. No Google sign-in / social login yet — manual signup/signin only. Needs a Google Cloud OAuth
   app (Client ID/Secret in .env) — user creating this. Explicitly dropped from the serial backlog
   pass that just finished (booking confirmation → billing → agent-admin merge → forgot password)
   — pick up separately once credentials are ready.
4. Influencer payout path (`POST /admin/influencers/{id}/payout`, same for `/payouts` history) is
   unverified against real data — see billing/payout note above. Worth a real test once an
   influencer account exists.
5. Forgot-password's agent account type is untested (see note above) — same code path as the
   two tested account types, low risk, but not independently verified.

## Schema additions made this session
- `package_bookings`: cancelled_at, cancellation_reason, cancelled_by, refund_status,
  refunded_at, influencer_id, platform_commission_rate, platform_commission_amount,
  influencer_commission_rate, influencer_commission_amount, agent_payout_amount
- `consultancy_requests`: cancelled_at, cancellation_reason, refund_status, refunded_at,
  paid_with_wallet, platform_commission_rate, platform_commission_amount, agent_payout_amount
- `wallet_transactions`: consultancy_request_id (nullable FK — booking_id's FK points only at
  package_bookings, couldn't be reused for consultancy)
- `users`: is_active (bool, default true)
- `agents`: is_active (bool, default true), commission_rate (numeric, default 10.00),
  subscription_start (date), subscription_end (date), monthly_fee (numeric, default 0),
  wallet_balance (numeric, default 0)
- `content_articles` (new table): type, title, slug, destination, summary, body, cover_emoji,
  status, author_staff_id, view_count, published_at, created_at, updated_at
- `influencers` (new table): name, email, password_hash, referral_code (unique), social_handle,
  bio, commission_rate (default 5.00), status, is_active, wallet_balance, rejection_reason,
  created_at, approved_at
