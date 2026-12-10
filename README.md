# The Lost & Found Detective

**An autonomous, multimodal, multi-agent Lost & Found platform for campus life, public spaces, and large events—powered by forensic trait splitting, spatiotemporal matching, anti-leak ownership interrogation, and gamified partner rewards.**

---

## 1. Overview & Problem Statement
Traditional campus Lost & Found portals suffer from three structural bottlenecks:
1. **Low Finder Motivation:** Good Samaritans rarely receive immediate recognition or tangible perks for turning in lost items.
2. **Claim Fraud & PII Leaks:** Posting unredacted photos (student IDs, serials, stickers) lets bad actors socially engineer ownership.
3. **Manual Triage Overhead:** Campus custodian desks manually sift through mismatched descriptions across buildings and timelines.

**The Lost & Found Detective** solves all three using a 4-agent Gemini/deterministic pipeline paired with **Detective Coins, Scout Streaks, Quick Bounties, Squad Rivalries, and a Campus/Brand Discount Vault**—all inside a sub-200 KB zero-build repository footprint.

---

## 2. System Architecture

```mermaid
flowchart TD
    SPA["Zero-Build SPA (Tailwind + GSAP 3.15.1 + Lucide)"] -->|"REST + RBAC Headers"| API["FastAPI Backend (backend/main.py)"]
    API --> SEC["Security & Pillow Compression (backend/security.py)"]
    API --> DB[("SQLite + JSON Embeddings (backend/database.py)")]
    API --> A1["Agent 1: Intake & Vision Forensic (intake_agent)"]
    A1 -->|"Public/Hidden Split + PII Flag"| A2["Agent 2: Spatiotemporal Matchmaker (matchmaker_agent)"]
    A2 -->|"Hybrid Score >= 65%"| A3["Agent 3: Adversarial Detective (detective_agent)"]
    A3 -->|"Confidence >= 80%"| A4["Agent 4: Recovery Coordinator (coordinator_agent)"]
    A3 -->|"< 50% after 2 tries"| ADMIN["Custodian Admin Review Queue"]
    A4 -->|"6-Digit PIN + Coins + Mystery Drop"| DB
    A1 & A2 & A3 & A4 -->|"Live Telemetry"| DB
```

---

## 3. Strict Size & Zero-Bloat Compliance
- **Repository Cap:** Strictly `< 10 MB` (measured `< 0.25 MB` excluding `.venv` / `.git`).
- **Zero Heavy ML / Node Dependencies:** No `torch`, `tensorflow`, `transformers`, `sentence-transformers`, `opencv-python`, `pandas`, `langchain`, `chromadb`, or `node_modules`.
- **Allowed Stack Only:** Python `3.11+` (`fastapi`, `uvicorn`, `google-genai`, `pydantic`, `python-dotenv`, `pillow`, `pytest`, `httpx`, built-in `sqlite3`, `math`, `json`, `hashlib`, `time`) + zero-build browser CDNs (Tailwind CSS, GSAP `3.15.1`, Lucide Icons).

---

## 4. 4-Agent AI Pipeline (`backend/agents.py`)
Every agent uses `google-genai` structured `response_schema` outputs when `GEMINI_API_KEY` is configured, falls back seamlessly to deterministic forensic heuristics when offline, and logs every step to `agent_logs`.

| Agent | Model | Core Responsibility |
| :--- | :--- | :--- |
| **`intake_agent`** | `gemini-3.5-flash-lite` | Extracts `category`, `brand`, colors, `ocr_text`, `condition`. Splits `public_traits` from `hidden_traits` and sets `has_sensitive_pii` for ID cards/faces. |
| **`matchmaker_agent`** | `gemini-embedding-001` | Generates JSON embeddings and scores opposite-type open items via Hybrid Match Score (`>= 65%` auto-creates `MatchCandidate`). |
| **`detective_agent`** | `gemini-3.8-flash` | Multi-turn ownership interrogation with anti-leak guardrails. `>= 80%` approves; `50–79%` triggers 1 follow-up; `< 50%` after 2 attempts locks for Custodian review. |
| **`coordinator_agent`** | Deterministic Engine | Issues 6-digit Handover PIN, assigns nearest Campus Custodian Desk & Smart Locker, credits Finder coins/streak/rank, and drops a Mystery Partner Perk. |

---

## 5. Spatiotemporal & Semantic Scoring Formulas
For every opposite-type pair `(Lost, Found)`, the Matchmaker computes:

$$\text{Hybrid Score} = 100 \times \left(0.60 \cdot S_{\text{semantic}} + 0.25 \cdot S_{\text{spatial}} + 0.15 \cdot S_{\text{temporal}}\right)$$

- **Semantic Cosine Similarity ($60\%$):** Bounded cosine similarity in $[0, 1]$ over `gemini-embedding-001` vectors (or 128-dim L2-normalized token/trigram vectors offline).
- **Spatial Proximity ($25\%$):** Exponential Haversine decay across 7 pre-seeded campus zones:
  $$S_{\text{spatial}} = \exp\left(-\frac{d_{\text{km}}}{0.6}\right)$$
- **Temporal Plausibility ($15\%$):**
  - Impossible timelines ($t_{\text{found}} < t_{\text{lost}} - 30\text{ min}$) receive **$0.0$**.
  - Recoveries within $0\text{–}48\text{ hours}$ score **$0.85\text{–}1.00$**, decaying smoothly thereafter.

---

## 6. Database Schema & Indexing (`backend/database.py`)
SQLite runs with `PRAGMA foreign_keys = ON` and `WAL` mode across 9 normalized tables:
- `campus_zones` (7 pre-seeded zones: Main Library, Student Union, Cafeteria, Lecture Hall Complex, Auditorium, Sports Complex, Main Gate)
- `users`, `items`, `match_candidates`, `interrogation_sessions`, `recoveries`
- `rewards_catalog` (6 partner perks), `redeemed_vouchers`, `agent_logs`
- Indexed on `items(item_type, status)`, `items(zone_id)`, `match_candidates(hybrid_score DESC)`, `agent_logs(created_at DESC)`, and `users(coins DESC)`.

---

## 7. Security, RBAC & Anti-Abuse Controls (`backend/security.py`)
- **Server-Side RBAC:** Custodian Admin routes (`/api/admin/*`) verify both `users.role == 'custodian_admin'` in SQLite and constant-time `hmac.compare_digest` against `CUSTODIAN_ADMIN_TOKEN` via `X-Admin-Token`.
- **Anti-Leak Protection:** `hidden_traits_json` and `embedding_json` are stripped from all public DTOs (`sanitize_item_for_viewer`), and `sanitize_detective_question` blocks any hidden token from appearing in Detective prompts.
- **PII Redaction:** Items with `has_sensitive_pii = true` blur thumbnails and redact OCR text until the claimant passes verification or an Admin inspects.
- **Sliding-Window Rate Limiter:** Thread-safe in-memory limiter (`429 Too Many Requests`) protecting Detective answers (`5 req / 60s`), Check-ins, and Redemptions.
- **Image Pipeline:** Rejects `> 2 MB` raw files (`413`) and invalid MIME/bytes (`400`), strips EXIF metadata, and compresses via Pillow to `< 200 KB`.

---

## 8. Gamification, Retention & Partner Discount Vault
- **Earning Loops:** Found Report (`+50 Coins`), Daily Radar Check-in (`+15 Coins`, once/day), Verified Recovery (`+250 Coins + Optional Owner Bounty`).
- **Streak Multiplier:** Scales linearly from `Day 1 (1.0x)` to `Day 7+ (2.0x)`.
- **Progression Ranks:** *Rookie Scout* (`0+`) → *Field Agent* (`250+`) → *Lead Detective* (`550+`) → *Campus Sherlock* (`1000+`).
- **Partner Discount Vault:** Redeem coins for Campus Cafeteria (`150`), Print Hub (`100`), Library Late Fee Waiver (`200`), Zomato/Swiggy ₹100 Off (`300`), BookMyShow 20% Off (`350`), and Campus Fest VIP Pass (`500`).
- **Squad Rivalry Leaderboard:** Live competition across *AI & ML Squad*, *CSE Dept*, *Robotics Club*, and *Hostel Block A*.

---

## 9. Campus Monetization & B2B2C Business Model
1. **Campus SaaS Licensing:** Annual per-institution deployment for universities, tech parks, and stadiums/festivals.
2. **Sponsored Partner Drops:** Local cafes, bookstores, and delivery brands sponsor Mystery Perks & Vault coupons in exchange for high-intent student footfall.
3. **Priority Event Lost & Found:** Paid white-label event passes for concerts, hackathons, and campus fests.

---

## 10. UI/UX Design & Accessibility System
The zero-build SPA (`static/index.html`, `static/styles.css`, `static/app.js`) implements a clean university utility aesthetic inspired by Linear, Notion, and Stripe:
- Warm off-white canvas (`#F8F9FA`), pure white cards (`#FFFFFF`), `1px` borders (`#E5E7EB`), charcoal text (`#111827`), and restrained University Navy (`#1E3A8A`) accent.
- WCAG AA/AAA contrast, skip-to-content navigation, `aria-live="polite"` status alerts, `:focus-visible` outlines, `Escape` modal dismissal, and `@media (prefers-reduced-motion: reduce)` support.
- Client-side canvas image compression (`< 150 KB` preview) and subtle `150ms` CSS transitions.

---

## 11. REST API Reference

| Method & Path | Role | Description |
| :--- | :--- | :--- |
| `GET /api/health` | Public | Server & AI mode status (`gemini_live` or `offline_fallback`) |
| `GET /api/bootstrap` | User | Hydrates HUD, sanitized items, matches, logs, vault & leaderboards |
| `POST /api/items` | Student/Admin | JSON or multipart intake (`intake_agent` + `matchmaker_agent`) |
| `POST /api/interrogations/start` | Claimant | Starts/resumes blind Detective Room session |
| `POST /api/interrogations/{id}/answer` | Claimant | Rate-limited semantic evaluation + Coordinator trigger |
| `POST /api/recoveries/{id}/reveal` | Owner/Finder | Unlocks Mystery Partner Perk code |
| `POST /api/rewards/checkin` | Student | Daily `+15 × streak` check-in (`409` if already claimed today) |
| `POST /api/rewards/redeem` | Student | Atomic coin deduction & promo voucher generation |
| `GET /api/admin/queue` | Custodian Admin | Lists locked fraud claims and pending PIN handovers |
| `POST /api/admin/verify-pin` | Custodian Admin | Verifies 6-digit PIN and marks item `RECOVERED` |
| `POST /api/admin/resolve-locked` | Custodian Admin | Overrides/approves or rejects locked claims |
| `POST /api/demo/seed` | Public | One-click seeder loading 4 realistic campus scenarios |

---

## 12. Local Setup & Environment Configuration
```bash
# 1. Create virtual environment & install minimal dependencies
python -m venv .venv
.venv\Scripts\activate      # Windows
pip install -r requirements.txt

# 2. Configure environment (leave GEMINI_API_KEY blank for offline demo mode)
copy .env.example .env

# 3. Start FastAPI server
uvicorn backend.main:app --reload --port 8000
```
Open `http://127.0.0.1:8000` and click **Load Realistic Scenarios** in the top bar to test the full pipeline in 15 seconds. For Custodian Admin testing, switch persona to **Officer Vikram Rao (Admin)** and enter the token configured in `CUSTODIAN_ADMIN_TOKEN` (default `custodian-secret-key` from `.env.example`).

---

## 13. Running Tests & Size Audit
```bash
# Run complete unit + integration + edge-case QA suite
pytest -v

# Audit repository size excluding .venv and .git (must be < 10 MB)
du -sh --exclude=.venv --exclude=.git .
```

---

## 14. Project Structure & Roadmap
```text
lost and found/
├── .github/workflows/ci.yml
├── backend/
│   ├── __init__.py
│   ├── schemas.py       # Pydantic API & Gemini structured output models
│   ├── database.py      # SQLite schema, WAL, indexes, lru_cache lookups
│   ├── security.py      # RBAC, rate limiter, Pillow <150KB compression, DTO sanitizer
│   ├── agents.py        # 4-agent Gemini pipeline + spatiotemporal math + offline fallback
│   └── main.py          # FastAPI routes, GZip & security headers middleware, demo seeder
├── static/
│   ├── index.html       # Zero-build Tailwind + Lucide SPA with semantic landmarks
│   ├── styles.css       # Clean light utility theme, WCAG contrast, focus-visible rings
│   └── app.js           # Client state, <150KB canvas compression, accessible modal controls
├── tests/
│   ├── conftest.py      # Isolated temp SQLite & TestClient fixtures
│   ├── test_phase1.py   # DB schema, WAL, indexes, caches, rate limiter, RBAC
│   ├── test_phase2.py   # Spatiotemporal math, anti-leak guardrail, 4-agent flow
│   ├── test_phase3.py   # Integration tests for API, verification, PINs, perks
│   └── test_pipeline.py # Edge cases: 422/413/409/429, security headers, <150KB upload
├── pytest.ini
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```
**Next Roadmap Milestones:** Push notifications via WebPush/Email, QR smart-locker hardware integration, and multi-campus tenant isolation.
