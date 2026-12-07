# CleanSheet AI — Scale & Production Reminder List

These are the items to upgrade **once you have your first 1–2 paying subscribers** (everything else is already built):

1. **Switch Gemini API Key to Pay-As-You-Go (Data Privacy + Higher Limits)**
   - Attach a billing card in Google AI Studio (`aistudio.google.com`).
   - Why: Paid Gemini API tier removes free-tier rate limits (`429` errors) and ensures customer financial documents are **not** used by Google for model training.

2. **Upgrade Render from Free (\$0) to Starter (\$7/mo)**
   - Why: Eliminates the 30–50 second "cold start" wake-up delay after 15 minutes of inactivity.

3. **Page-by-Page Splitting for Huge PDFs (20–50+ Pages)**
   - Why: Splitting giant annual bank statement PDFs page-by-page with `pypdf` prevents hitting Gemini's single-response output token limit or Gunicorn's 120s timeout.

4. **Optional Custom Domain (~\$10/year)**
   - Connect a `.com` domain (e.g. `cleansheetai.com`) to Render for higher trust and Google SEO.
