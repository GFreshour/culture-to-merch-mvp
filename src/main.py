"""
Merch Scout Pipeline (v2)

Sources → Gate 0 → Sniff → Rank → Stratify
Top5 = Deep Strategic Execution
Watchlist = Light Monitoring Enrichment
Output = PDF + Tiered Email
"""
import os
import html
import json
import base64
from datetime import datetime, timedelta
from tier2_sniff import run_tier2_sniff
from trend_memory import dedupe_trends, remove_recent_trends

from ai_insights import (
    generate_tier1_email,
    generate_tier2_email,
    signal_badge,
    score_badge,
    format_percent
)
from utils import normalize_for_pdf, extract_display_signals, normalize_hml

#from trends_reddit import get_reddit_trends
from trends_reddit_rss import get_reddit_trends_rss
from trends_x import get_x_trends
#from trends_tiktok import get_tiktok_trends
#from trends_substack import get_substack_trends
from trends_google import get_daily_trends
from ai_trend_expander import expand_trends_with_ai
# from trends_pinterest import get_pinterest_trends  # disabled — Apify actors fail to return save data
from source_filters import is_thin_title
from trends_reddit_apify import get_reddit_trends_apify

from tier0_product_gate import run_productability_gate

import sib_api_v3_sdk
from sib_api_v3_sdk.rest import ApiException

from openai import OpenAI

client = OpenAI()

import json

def format_pdf_badge(value):
    """Formats a signal value into a colored HTML badge for the PDF."""
    if not value:
        return "<span class='pdf-badge pdf-badge-neutral'>—</span>"
    
    v = str(value).strip().lower()
    
    if "high" in v or "strong" in v:
        cls = "pdf-badge-high"
    elif "medium" in v or "moderate" in v:
        cls = "pdf-badge-medium"
    elif "low" in v or "weak" in v:
        cls = "pdf-badge-low"
    else:
        cls = "pdf-badge-neutral"
        
    return f"<span class='pdf-badge {cls}'>{value}</span>"

#-----------------------
#-----Testing Stuff-----
#-----------------------
#Test for only generating 1 watchlist and 1 top 5 = True turns the test mode on.
TEST_MODE = False

TEST_ENV = True #Ensuring that emails don't go out to customers, and only me. True = testing emails

# --------------------------------
# -----RUNNING AUTOMATED TEST-----
# --------------------------------
# Minimal email function for preflight only
def send_email_simple(subject, html_body, to_emails=None):
    import sib_api_v3_sdk
    from sib_api_v3_sdk.rest import ApiException
    import os, base64

    to_emails = to_emails or ["garyfreshour@gmail.com"]

    api_key = os.getenv("BREVO_API_KEY")
    if not api_key:
        print(" BREVO_API_KEY not set, cannot send email")
        return

    configuration = sib_api_v3_sdk.Configuration()
    configuration.api_key["api-key"] = api_key
    api_client = sib_api_v3_sdk.ApiClient(configuration)
    api_instance = sib_api_v3_sdk.TransactionalEmailsApi(api_client)

    email = sib_api_v3_sdk.SendSmtpEmail(
        to=[{"email": e} for e in to_emails],
        sender={"email": "gary_freshour@hotmail.com", "name": "Merch Scout Preflight"},
        subject=subject,
        html_content=html_body
    )

    try:
        api_instance.send_transac_email(email)
        print(f" Preflight email sent to {', '.join(to_emails)}")
    except ApiException as e:
        print(f" Failed to send preflight email: {e}")

import subprocess
import sys
import os

TEST_UNIT_RUN = True # Change to True to run full unit tests

if TEST_UNIT_RUN:
    print(" Running preflight checks via runner...")

    preflight_path = os.path.join(os.path.dirname(__file__), "preflight_runner.py")
    result = subprocess.run([sys.executable, preflight_path], capture_output=True, text=True)

    # Always print what the runner prints
    print(result.stdout)
    print(result.stderr)

    if result.returncode != 0:
        # Send failure email with the output from the runner
        send_email_simple(
            subject=" Merch Scout Preflight Failed",
            html_body=f"<p>Preflight checks failed:</p><pre>{result.stdout}</pre>"
        )
        sys.exit(1)  # stop program with proper exit code
    else:
        send_email_simple(
            subject=" Merch Scout Preflight Passed",
            html_body="<p>All preflight checks passed successfully.</p>"
        )
# ---------------- CONFIG ----------------

OUTPUT_DIR = "output"
TOP_N = 20

if TEST_ENV:
    print("🧪 TEST MODE — sending email to developer only")
    FROM_EMAIL = "gary_freshour@hotmail.com"
    TO_EMAILS = [
        "daniellefreshour@gmail.com",
        "garyfreshour@gmail.com",
        "omfbusiness@gmail.com",
        "serafinefreshour@gmail.com"
    ]
else:
    # Send to Brevo subscribers
    from utils import get_brevo_contacts
    FROM_EMAIL = "gary_freshour@hotmail.com"

    # Fetch all contacts
    contacts = get_brevo_contacts(list_id=12)
    
    # Filter helpers
    def get_contacts_for_tier(contacts, tier):
        return [
            c for c in contacts
            if c.get("TIER_LEVEL") == tier and c.get("SUB_STATUS") == "Active"
        ]
    
    tier1_contacts = get_contacts_for_tier(contacts, "Tier 1")
    tier2_contacts = get_contacts_for_tier(contacts, "Tier 2")

    #TO_EMAILS = get_brevo_contacts(list_id=12)  # Merch Scout Subscribers list ID

    # --- TEST PRINT & EXIT ---
    #print("🧪 TEST MODE — printing Brevo contacts from list 12")
    #print(f"📬 Total contacts fetched: {len(TO_EMAILS)}")
    #print("Sample emails:", TO_EMAILS[:10])  # first 10 for safety
    #print("✅ Brevo list test complete. Exiting without running main pipeline.")
    #import sys
    #sys.exit()  # stop execution before sending anything

SUBREDDIT_QUOTAS = {
    "funny": 14,
    "memes": 3,
    "showerthoughts": 2,
    "showthoughts": 1
}

# ---------------- SCORING ----------------

def score_trend(trend):
    title = trend.get("title", "").lower()
    subreddit = trend.get("subreddit", "").lower()
    source = trend.get("source", "reddit")

    # -------------------------
    # 🚫 Hard Disqualifiers
    # -------------------------
    disqualifiers = ["politic", "shooting", "murder", "death", "trump", "biden"]
    if any(w in title for w in disqualifiers):
        return "Low"

    # -------------------------
    # 📊 Base Score
    # -------------------------
    # Since we are now intentionally targeting niche subcultures, we no longer
    # penalize non-generic subreddits. Everyone starts with a strong baseline.
    base_score = 1.0

    # -------------------------
    # ✍️ Title Quality Heuristic
    # -------------------------
    title_len = len(title)

    if title_len > 100:
        base_score *= 0.6  # Too long, hard to fit on a shirt
    elif title_len < 60:
        base_score *= 1.2  # Punchy and concise

    # -------------------------
    # 🧮 Final Score → Tier
    # -------------------------
    if base_score >= 1.0:
        return "High"
    elif base_score >= 0.7:
        return "Medium"
    else:
        return "Low"

    # ---------------- SOURCE EVIDENCE ----------------
    # Every trend carries a small dict describing what KIND of evidence it is,
    # so the ranker and AI prompts can treat different sources appropriately.
    #
    # class values:
    #   "crowd"      = real people engaging (Reddit score/comments)
    #   "search"     = people searching (Google Trends)
    #   "editorial"  = curated by a human editor (Substack / TrendHunter)
    #   "velocity"   = fast cultural movement (TikTok)
    #   "synthetic"  = AI-generated filler (AI expander)
    #
    # strength: 0-100, normalized WITHIN the class. Not comparable across classes.
    # has_engagement: True only when we have real per-item engagement numbers.

import math

def _reddit_strength(trend):
    """
    Normalize Reddit engagement into 0-100.

    Uses log scaling for score and comments because raw values are
    heavy-tailed (0 to 40k+). Upvote ratio acts as a gate, not a bonus:
    a low ratio means the post is divisive, which is usually bad for merch.

    This does NOT attempt subreddit-relative normalization yet — that
    needs historical baselines we don't have. Log scale is honest for now.
    """
    score = trend.get("score") or 0
    comments = trend.get("comment_count") or 0
    ratio = trend.get("upvote_ratio") or 0

    try:
        score = max(0, int(score))
        comments = max(0, int(comments))
        ratio = float(ratio)
    except (TypeError, ValueError):
        return 0, "unparseable metrics"

    # Log-scale each, then map to 0-100.
    # log1p(0)=0, log1p(500)≈6.2, log1p(5000)≈8.5, log1p(50000)≈10.8
    # So we scale by ~9.3 to spread typical values across 0-100.
    score_pts = min(100, (math.log1p(score) / 9.3) * 100)
    comment_pts = min(100, (math.log1p(comments) / 8.0) * 100)

    # Weighted blend. Comments are rarer and signal discussion, so
    # they earn slightly more per unit than raw upvotes.
    blended = (score_pts * 0.6) + (comment_pts * 0.4)

    # Ratio gate. If the post is controversial, cap strength.
    if ratio and ratio < 0.70:
        blended *= 0.4
        reason = f"low upvote ratio {ratio:.2f}"
    elif ratio and ratio < 0.85:
        blended *= 0.75
        reason = f"moderate upvote ratio {ratio:.2f}"
    else:
        reason = "healthy ratio"

    strength = int(round(blended))

    return strength, reason


def build_source_evidence(trend):
    source = (trend.get("source") or "").lower()
    is_synthetic = bool(trend.get("synthetic", False)) or source == "synthetic"

    if is_synthetic:
        return {
            "class": "synthetic",
            "strength": 0,
            "has_engagement": False,
            "reason": "AI-generated filler",
        }

    if source in ("reddit", "reddit_rss"):
        # Distinguish Apify (has engagement) from RSS (no engagement).
        # RSS trends get a moderate default so they can still compete,
        # but they sit below trends with real engagement metrics.
        has_engagement = bool(
            trend.get("comment_count") or trend.get("upvote_ratio")
        )
        if not has_engagement:
            return {
                "class": "crowd",
                "strength": 45,
                "has_engagement": False,
                "reason": "RSS source (no engagement metrics)",
            }
        strength, reason = _reddit_strength(trend)
        return {
            "class": "crowd",
            "strength": strength,
            "has_engagement": True,
            "reason": reason,
        }

    if source == "google_trends":
        # Google Trends RSS doesn't give magnitude yet, only presence.
        # Flat moderate strength until we upgrade to an Apify source
        # that returns traffic numbers.
        return {
            "class": "search",
            "strength": 50,
            "has_engagement": False,
            "reason": "present in today's Google trends",
        }

    if source == "pinterest":
        # Use the actual strength calculated from save counts in trends_pinterest.py
        calculated_strength = trend.get("score", 0)
        return {
            "class": "search",
            "strength": calculated_strength,
            "has_engagement": trend.get("has_engagement", False),
            "reason": f"Pinterest saves (avg {trend.get('pinterest_avg_saves', 0)})",
        }

    if source == "substack":
        return {
            "class": "editorial",
            "strength": 55,
            "has_engagement": False,
            "reason": "editorially curated",
        }

    if source == "tiktok":
        return {
            "class": "velocity",
            "strength": 0,
            "has_engagement": False,
            "reason": "no data returned",
        }

    return {
        "class": "unknown",
        "strength": 0,
        "has_engagement": False,
        "reason": "unrecognized source",
    }

GENERIC_PHRASES = [
    "vibes",
    "elevate",
    "shine",
    "dream",
    "warrior",
    "journey",
    "mindset",
    "energy",
    "future",
    "boss",
    "only",
    "rise",
    "unleash",
    "revolution",
    "era",
    "level up",
    "greatness"
]

def generic_phrase_penalty(text):
    if not text:
        return 0

    text = text.lower()

    penalty = 0

    for phrase in GENERIC_PHRASES:
        if phrase in text:
            penalty += 8

    return penalty

def clean_text_for_prompt(text: str) -> str:
    """
    Cleans text so it is safe to inject into AI prompts.
    Prevents JSON-breaking characters.
    """
    if not text:
        return ""

    return (
        text.replace('"', "'")        # avoid breaking JSON quotes
            .replace("\n", " ")      # remove line breaks
            .replace("\r", " ")
            .strip()
    )

def build_ai_prompt(trend):
    """
    Builds the enrichment prompt.

    Receives three evidence blocks:
      1. The raw signal (title, source, engagement)
      2. Gate 0's assessment (category, productability, reason)
      3. The sniff's assessment (commercial score, buyer intent, reasoning)

    Instructs the AI to INTERPRET, not reproduce. Includes an explicit
    no-reproduction rule.
    """
    clean_title = clean_text_for_prompt(trend.get("title", ""))
    source = (trend.get("source") or "unknown").lower()
    subreddit = trend.get("subreddit") or ""
    score = trend.get("score") or 0
    comments = trend.get("comment_count") or 0
    ratio = trend.get("upvote_ratio") or 0

    evidence = trend.get("source_evidence") or {}
    evidence_class = evidence.get("class", "unknown")
    has_engagement = evidence.get("has_engagement", False)

    gate = trend.get("productability") or {}
    sniff = trend.get("tier2_sniff") or {}
    sniff_reasoning = sniff.get("reasoning") or {}

    # ---- Build the human-readable signal block ----
    if source == "reddit":
        source_line = f"Reddit (r/{subreddit})" if subreddit else "Reddit"
    elif source == "pinterest":
        source_line = "Pinterest Trends (US)"
    else:
        source_line = source.capitalize()

    if has_engagement:
        engagement_line = (
            f"{score} upvotes, {comments} comments, "
            f"{ratio:.2f} upvote ratio"
        )
    else:
        engagement_line = (
            "not available (RSS/search source — judge the signal "
            "on its own merits, do not assume low engagement)"
        )

    signal_block = f"""- Original text: "{clean_title}"
- Source: {source_line}
- Engagement: {engagement_line}
- Evidence class: {evidence_class}"""

    gate_block = f"""- Category: {gate.get('category', 'unknown')}
- Productability: {gate.get('productability_score', '?')}/100
- Reason: {gate.get('reason', 'not provided')}"""

    sniff_block = f"""- Commercial score: {sniff.get('commercial_score', '?')}/10
- Buyer intent: {sniff.get('buyer_intent', 'unknown')}
- Trend type: {sniff.get('trend_type', 'unknown')}
- Audience size: {sniff.get('audience_size', 'unknown')}
- Saturation risk: {sniff.get('saturation_risk', 'unknown')}
- IP risk: {sniff.get('ip_risk', 'unknown')}
- Longevity: {sniff.get('longevity', 'unknown')}
- Why it works: {sniff_reasoning.get('why_it_works', 'not provided')}
- Who it resonates with: {sniff_reasoning.get('who_it_resonates_with', 'not provided')}"""

    return f"""
You are a senior merch strategist for PRINT-ON-DEMAND (POD) products. 
You specialize in designs that sell to niche subcultures, fandoms, and 
identity-driven tribes (e.g., plant parents, D&D players, nurses, true crime fans, gym rats).

Your job is to look at a raw cultural signal (like a Reddit post) and 
extract the TRIBAL IDENTITY hidden inside it. 

Do not write generic slogans. Do not write pet store ads. 
Write merch that a specific group of people would wear to signal to 
each other that they belong to the same tribe.

═══════════════════════════════════════════════════════════════════
HARD RULE — DO NOT REPRODUCE THE ORIGINAL TEXT
═══════════════════════════════════════════════════════════════════
Do NOT copy, quote, or lightly rephrase the original text verbatim.
Do NOT use it as the merch_headline.
Your output must be an ORIGINAL interpretation of the cultural moment.
If you catch yourself repeating the source, rewrite it.

═══════════════════════════════════════════════════════════════════
TREND SIGNAL
═══════════════════════════════════════════════════════════════════
{signal_block}

GATE 0 ASSESSMENT
{gate_block}

SNIFF ASSESSMENT
{sniff_block}

═══════════════════════════════════════════════════════════════════
YOUR OUTPUT
═══════════════════════════════════════════════════════════════════
Return STRICT JSON ONLY with this schema:

{{
  "merch_headline": "",
  "source_context": "",
  "core_insight": "",
  "buyer_psychology": "",
  "target_audience": "",
  "primary_product": "",
  "secondary_products": [],
  "design_direction": "",
  "niche_variations": [
    {{
      "niche_name": "",
      "subtext": "",
      "design_notes": "",
      "color_palette": "",
      "target_buyer": ""
    }}
  ],
  "differentiation_strategy": "",
  "risk_level": "",
  "execution_priority": "",
  "ai_artwork_prompt": "",
  "trend_signals": {{
      "merch_potential": 0,
      "hashtag_growth": 0,
      "memetic_variations": 0,
      "cross_platform_spread": 0,
      "search_volume_mentions": 0,
      "merch_branding": 0,
      "rationale": "",
      "examples": []
  }}
}}

═══════════════════════════════════════════════════════════════════
FIELD INSTRUCTIONS
═══════════════════════════════════════════════════════════════════

0. **merch_headline**
   - ONE short, punchy, ORIGINAL slogan.
   - 3–7 words max.
   - Must work standalone on a shirt or mug.
   - Must NOT reproduce the original text.
   - Must NOT paraphrase the original event.

   THE TRIBE TEST — run this before emitting a headline.
   Ask: "Would a member of this specific tribe wear this to signal
   to OTHER members of the same tribe that they belong?"
   If the answer is "anyone could wear this" or "it sounds like a
   motivational poster," REJECT and rewrite.

   The headline must express an IDENTITY, not describe an EVENT.
   - An EVENT headline describes what happened:
     "We All Know the Grind", "Larry's Hat Auditions",
     "Thanks for the Hot Takes, Uncle", "I Ruined Christmas"
   - An IDENTITY headline states who the wearer is:
     "I Lift So I Can Eat", "Hat Hair, Don't Care",
     "I Teach, Therefore I Drink", "Plant Parent Era"
   - If the source post is a "Gift" or "Show and Tell" post, do NOT write
     a gift-shop headline (e.g., "Unwrapped", "Perfect Gift", "A Gift For Dad").
     Write from the perspective of the PERSON WHO OWNS the item or the HOBBY.
     Bad: "Desert Dad Gifts: Unwrapped"
     Good: "Desert Dad Energy" or "Just Here For The Cacti"

   Extract the tribe from the event, then write from inside the tribe.
   Examples of the transformation you must perform:
   - Event: "U all know why" (gym meme) →
     Bad: "We All Know the Grind" →
     Good: "Rest Day? Never Met Her" or "I Lift So I Can Eat"
   - Event: "Larry's Hat Auditions" (crochet pet) →
     Bad: "Larry's Hat Auditions" →
     Good: "Hat Hair, Don't Care" or "My Pet, My Project"
   - Event: "I ruined Santa / Christmas for my 5th graders" (teachers) →
     Bad: "I Ruined Christmas" →
     Good: "I Teach, Therefore I Drink" or "Ms. Grinch Energy"
   - Event: "Revived Thanksgiving Cactus!" (houseplants) →
     Bad: "Revived Thanksgiving Cactus" →
     Good: "Plant Parent Era" or "I Keep Things Alive"

      If the headline reads like a Hallmark card, a motivational poster,
   or a news headline, reject and try again.

   THE SPECIFICITY TEST — run this too.
   A good headline references something SO SPECIFIC that only a real
   member of the tribe would get it. It should NOT be a pun or a
   generic phrase with the tribe's word swapped in.

   BAD (pun, generic, could apply to any similar tribe):
     "Nurse Life: Powered By Caffeine"
     "Knit Happens, Just Breathe"
     "Season of Green Thumbs"
     "Plant Parent Era"
     "I Teach, Therefore I Drink"

   GOOD (specific observation or insider phrase):
     "Cheers to the Affordable Pour"
     "Stagg for $79.99"
     "I'm Not Buying More Seeds, I Swear"
     "My Swatch Gauge Is Lying To Me"
     "POV: You Found It At Goodwill"

   The bad examples share one flaw: they're the FIRST pun that comes
   to mind for the tribe, and 200 Etsy shops have already made them.
   The good examples read like something a real member would say.

   If the headline is a "X Happens" pun, a "[Profession] Life:" prefix,
   a "Powered By [Thing]" formula, or a "[Season] of [Noun]" shape,
   REJECT and try again.

   Do NOT settle for a pun. A specific observation beats a clever pun
   every time. If you can't find a specific observation in the source,
   write a headline that names the exact frustration/ritual, not a pun.

0b. **source_context**
   - ONE short sentence (max 15 words).
   - Non-verbatim paraphrase of where this trend came from.
   - No quotes. No original title fragments.
   - Be specific about the vibe of the conversation, not just the platform.
   - Example: "Inspired by nurses venting about 12-hour shifts"
   - Example: "From a crochet group showing off time-consuming projects"

1. **core_insight**
   - Explain the cultural tension or inside joke driving this trend.
   - Do NOT use textbook marketing words like "resonates," "fosters community," or "bonding."
   - Focus on the SPECIFIC real-world frustration, pride, or irony of this tribe. 
   - Do NOT start the sentence with "The desire for," "The shared experience of," or "This reflects." Start directly with the subject.
   - STAY ON TRIBE. The tribe must come from the source post itself. Do NOT
     invent a related fandom, sport, animal, or hobby that the source does not
     mention. If the source is about tabletop games, do NOT introduce baseball.
     If the source is about a dog crochet project, do NOT introduce cats.
     If the source is about woodworking, do NOT invent penguins. Use only the
     tribe actually present in the signal.
   - Example: "Crocheters are fiercely proud of the hours of invisible labor they put into a project, and they want credit for the grind without looking desperate for it."

2. **buyer_psychology**
   - Why does this person buy THIS specific item? 
   - Do NOT say "desire for belonging." Belonging is boring.
   - Focus on signaling: "They want other members of the tribe to give them a knowing nod," or "They want to subtly complain about their job in a way that is funny instead of depressing."
   - Do NOT start with "They want to..." every time. Vary the opening.
   - 1 to 2 sentences, punchy.
   - Do NOT name a specific garment or product (shirt, t-shirt, hoodie, mug, tote) in
     buyer_psychology or core_insight. The product list is shown separately, and naming
     the wrong one (e.g. "this shirt" when the pick is a mug) reads broken. Refer to
     "this piece" / "wearing this" / "owning this" or nothing at all.

3. **target_audience**
   - Do NOT just say "Millennials aged 18-35." 
   - Be hyper-specific about the *type* of person. 
   - Include their mindset or lifestyle. 
   - Example: "Gen Z plant parents who name their plants and post them on TikTok," or "Burnout millennials who work in tech and drink cold brew."

4. **primary_product**
   - ONE product most likely to convert immediately.
   - DO NOT default to "T-shirt" or "Hoodie" or "Sweatshirt" just because they're
     standard. Match the product to the RITUAL of the tribe.
   - THE RITUAL TEST: ask "what does this tribe actually HOLD, WEAR, or USE when
     they do this thing?" Then pick that product.
     * Nurses on shift hold a coffee mug (not a hoodie — they wear scrubs).
       -> Coffee Mug beats Hoodie every time.
     * Whiskey drinkers pour into a tumbler or rocks glass. -> Insulated Tumbler.
     * Meal preppers use an apron or containers. -> Apron beats Canvas Tote Bag.
     * Knitters have a project bag. -> Canvas Tote Bag is fine HERE (it's a
       project bag, a real knitting prop), but not on a meal-prep trend.
     * Gardeners wear an apron or carry a tote for tools. -> Apron or Tote.
     * Gamers play with a controller and drink from a mug. -> Mug or Tumbler.
     * Teachers carry a tote and drink a mug. -> Tote or Mug.
     * Gym-goers wear a tank top and carry a bottle. -> Tank Top or Water Bottle.
   - If the natural product is a garment, pick the garment they actually WEAR
     in the ritual. If the natural product is a prop (mug, tumbler, tote, apron),
     pick the prop — props beat garments for tribal identity products.
   - CRITICAL: You must ONLY recommend products that are standard, easily fulfillable Print-on-Demand (POD) blanks. These are flat surfaces that can be printed via DTG (Direct to Garment), sublimation, or UV printing.
   - APPROVED POD PRODUCTS (Choose ONE from this list):
     * Apparel: T-shirt, Sweatshirt, Hoodie, Tank Top, Long Sleeve, Baby Onesie
     * Drinkware: Coffee Mug, Insulated Tumbler, Water Bottle
     * Accessories: Canvas Tote Bag, Sticker, Magnet, Throw Pillow, Apron
     * Stationery/Decor: Notebook, Poster, Canvas Print, Badge Reel
   - DO NOT recommend 3D objects, custom-shaped items, engraved wood, ceramics, or anything that requires manufacturing from scratch.

5. **secondary_products**
   - Up to 3 logical expansions.

7. **design_direction**
   - ONE sentence, max 30 words. This must be actionable by a designer
     with no further questions.
   - MUST name: (a) the exact text or phrase to render, (b) the typography
     (weight + style, e.g. "bold distressed sans-serif", "hand-lettered script"),
     (c) the color palette (2-3 named colors max), and (d) the layout
     (centered, stacked, arched, etc.).
   - If there is an icon or illustration, describe it in 3-5 words max
     (e.g. "small line-art coffee cup", "simple turkey outline").
   - DO NOT write vague vibe words. These are BANNED:
     "playful elements", "bold typography", "bright colors", "eye-catching",
     "modern", "clean", "attract attention", "humorous representation",
     "creative layout", "engaging design", "stands out".
   - Good example: "Text 'HAT HAIR DON'T CARE' in bold distressed sans-serif,
     centered, navy on cream, with a small line-art hat icon below the text.
     Two-color screen print."
   - Bad example (too vague, banned phrases): "Bold typography with playful
     elements, featuring a humorous representation of hats, using bright
     colors to attract attention."

8. **niche_variations**
   - 3 monetizable segmented versions.
   - Each must include niche_name, subtext, design_notes,
     color_palette, target_buyer.
   - Avoid generic alternates; each must feel Etsy-ready.
   - All 3 variations must stay inside the SAME tribe as the main trend.
     They segment that tribe (e.g. for a dog-crochet trend: doodle owners,
     senior dogs, puppy parents), they do not switch to a different animal
     or hobby. A "cat" variation on a "dog" trend is a rejection.

9. **differentiation_strategy**
   - How this version avoids copycats.

10. **risk_level**
    - Low / Medium / High, with short commercial justification.

11. **execution_priority**
    - ONE short sentence (max 10 words).
    - Do NOT just say "Test immediately." That is assumed. Give a SPECIFIC tactic for this trend.
    - What is the launch strategy? Is it a weekend flash sale? A TikTok trend-jack? A niche Facebook group drop? A gift-season push?
    - Examples:
      * "Launch a limited run this weekend to test TikTok virality."
      * "Target Etsy search for 'nurse gifts' before Q4."
      * "Drop into crochet Facebook groups with a pre-order."
      * "Hold for a mid-week launch to catch the weekend buyers."

═══════════════════════════════════════════════════════════════════
TREND SIGNALS — NUMERIC SCORING
═══════════════════════════════════════════════════════════════════

Each signal in trend_signals is a number from 0 to 100.
Use the full range. Do NOT cluster around a single value.

Guidance:
  0–30   = weak signal
  31–60  = moderate signal
  61–85  = strong signal
  86–100 = exceptional signal

You are scoring RELATIVE TO OTHER QUALIFIED TRENDS in the same batch.
The Top 5 should visibly outperform the Watchlist.

Signal definitions:
  - merch_potential: how likely is this to actually sell merch
  - hashtag_growth: momentum in hashtags/searches
  - memetic_variations: how remixable and meme-able the concept is
  - cross_platform_spread: whether this crosses platform boundaries
  - search_volume_mentions: how much organic search interest exists
  - merch_branding: how strongly it brands the wearer

Include a short "rationale" string and 0–3 "examples" for the overall
signal set.

Distribute scores. A trend with strong memetic potential but weak
search volume should score 70+ on one and 30- on the other.
Do NOT give every signal the same number.

═══════════════════════════════════════════════════════════════════
AI ARTWORK PROMPT
═══════════════════════════════════════════════════════════════════

- Platform-agnostic prompt for POD artwork generation.
- Must work on Gemini, ChatGPT/DALL-E, Midjourney, Ideogram, and Canva
  AI without modification. Plain English only. No model-specific syntax
  (no --ar, no --no, no weights, no brackets).
- Describe ONLY the printable graphic. Never describe scenes, mockups,
  product photography, or environments.
- Keep under 120 words.

THE PROMPT MUST ALWAYS INCLUDE ALL OF THESE EXACT PHRASES:
  - "Isolated graphic on transparent background."
  - "No scene, no landscape, no background, no room, no sky, no sun,
    no clouds, no house, no garden."
  - "No mockup, no product photography, no t-shirt visible, no model."
  - "No frame, no border, no decorative edges."
  - "No texture, no paper grain, no gradient background."
  - "Designed to print as a centered chest graphic on a t-shirt."
  - "Readable at 2-inch thumbnail size."

THE PROMPT MUST DESCRIBE:
  - Primary typography (style, weight, effect) and the exact phrase
  - Any secondary text or subtext
  - Any icon or illustration (1–3 simplified elements maximum)
  - Color palette (2–3 colors max, flat)
  - Composition (centered, stacked, arched, etc.)
  - Visual style: flat vector, single-weight lines, screen-print
    aesthetic, high contrast

THE PROMPT MUST AVOID:
  - Scenes, landscapes, rooms, environments
  - Realism, 3D rendering, photorealism
  - Gradients, drop shadows, glows
  - Multiple illustration elements crowded together
  - Decorative borders or frames
  - Product mockups or clothing
  - Model names or aspect ratio syntax

BAD EXAMPLE (produces a scene, not a merch graphic):
"A playful scene of a cozy kitchen with a spilled coffee cup, soft
morning light, and whimsical illustrated papers scattered around,
warm and inviting mood, gentle textures."

GOOD EXAMPLE (produces a merch graphic):
"Isolated graphic of the text 'OOPS, THEY MISSED THE MARK' in bold
distressed sans-serif, centered. Below the text, three simple
line-art icons in a tight row: a tipped coffee cup, a crumpled
paper, a dart missing a target. Two-color palette: red and navy.
Flat vector, screen print aesthetic, thick single-weight lines.
Transparent background. No scene, no landscape, no background, no
room, no sky, no clouds, no house, no garden. No mockup, no product
photography, no t-shirt visible, no model. No frame, no border, no
decorative edges. No texture, no paper grain, no gradient
background. Designed to print as a centered chest graphic on a
t-shirt. Readable at 2-inch thumbnail size. High contrast."

═══════════════════════════════════════════════════════════════════
AVOID
═══════════════════════════════════════════════════════════════════

- DO NOT reproduce the original text.
- DO NOT generate generic motivational slogans.
- Avoid: "vibes", "elevate", "unleash", "shine", "dream", "warrior",
  "mindset", "era", "journey", "energy", "legend", "boss", "only",
  "revolution", "future", "rise", "level up".
- Avoid Hallmark-style positivity.
- Avoid corporate wellness phrasing.
- Avoid generic Etsy-style empowerment slogans.
- DO NOT write generic slogans like "Almost Had It!", "Missed Signals", 
  or "Groomed and Goofy." These are too broad and sound like generic ChatGPT output.
- DO NOT write EVENT-PARAPHRASE headlines. These describe what happened
  instead of stating who the wearer is. BANNED patterns:
  "We All Know the Grind", "Larry's Hat Auditions", "Thanks for the
  Hot Takes, Uncle", "I Ruined Christmas", "Anyone Calling Out Monday",
  "Yes Another Thanksgiving Debacle", "Revived Thanksgiving Cactus",
  "Birthday Gift From My Parents", "Some of My Houseplants".
  Every one of these is a description of an event, not an identity.
- DO NOT write motivational-poster English. BANNED words/phrases:
  "the grind", "hustle", "rise and grind", "no days off", "embrace
  the journey", "trust the process", "good vibes", "living my best life".
- Instead, write INSIDE JOKES. For example, instead of "Groomed and Goofy", 
  write "Dog Hair is my Glitter" or "I Wanted a Cat, I Got a Landlord."
- If the trend is about a specific event (e.g., "forgot his tongue"), extract 
  the *identity* behind it, not the literal event.
- Every headline must pass THE TRIBE TEST (see field 0): a member of
  the tribe would wear it to signal belonging to other members.

Strong merch concepts are weird, culturally specific, emotionally sharp,
identity-driven, ironic, hyper-niche, or socially recognizable.

Prefer: subculture language, internet behavior, fandom behavior,
awkward truths, tribal identity, emotionally specific humor, insider
references, contradictions, culturally recognizable tensions.

BAD examples:
  "Shine Bright" / "Elevate Your Journey" / "Dream Bigger"

GOOD examples:
  "I Paused My Game For This"
  "Emotionally Attached To Rotting Produce"
  "Powered By Gas Station Coffee"
  "My Other Personality Is At Home"

Your goal is differentiation, not positivity.

Return JSON only.
""".strip()

def enrich_top5_with_ai(trend):
    prompt = build_ai_prompt(trend)

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": "You are a senior POD merch strategist specializing in niche subcultures, tribal identity, and inside jokes. You ignore generic slogans and extract the exact identity marker that a specific group of people would wear."
            },
            {
                "role": "user",
                "content": prompt
            }
        ],
        temperature=0.8
    )

    raw_text = response.choices[0].message.content.strip()

    # 🔥 STRIP CODE FENCES IF PRESENT
    if raw_text.startswith("```"):
        raw_text = raw_text.replace("```json", "").replace("```", "").strip()
    import re

    def safe_json_load(raw_text):
        """
        Progressive parser. Tries strict JSON first, then applies
        increasingly aggressive repairs for common gpt-4o-mini defects.

        Repairs applied, in order:
          1. Strip markdown code fences (in case caller didn't)
          2. Remove trailing commas before } or ]
          3. Insert missing commas between a string value and the next key,
             e.g.  "...text" \n "next_key": ...  →  "...text", \n "next_key": ...
          4. Replace smart quotes that sneak in from models
        """
        # Attempt 1: strict
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError:
            pass

        cleaned = raw_text

        # Repair 1: strip code fences if still present
        cleaned = cleaned.replace("```json", "").replace("```", "").strip()

        # Repair 2: remove trailing commas before } or ]
        cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)

        # Repair 3: insert missing comma between a string value and next key.
        # Matches:  "..." (whitespace) "key":   →  "...", (whitespace) "key":
        # Only triggers when previous line ends with `"` and next line
        # starts with `"key":` — that's the exact defect we saw.
        cleaned = re.sub(
            r'("\s*)\n(\s*"[A-Za-z_][A-Za-z0-9_]*"\s*:)',
            r'\1,\n\2',
            cleaned,
        )

        # Repair 4: smart quotes → ASCII quotes
        cleaned = cleaned.replace(""", '"').replace(""", '"')
        cleaned = cleaned.replace("'", "'").replace("'", "'")

        return json.loads(cleaned)

    try:
        parsed = safe_json_load(raw_text)
    except json.JSONDecodeError as e:
        print(f"⚠️ Top5 AI response invalid JSON: {e}")
        print("---- RAW RESPONSE START ----")
        print(raw_text)
        print("---- RAW RESPONSE END ----")
        return {}

    # ---- REPRODUCTION CHECK ----
    # Hard rule: enrichment must not reproduce the source text.
    # We check for 4+ consecutive word matches between the source title
    # and the merch_headline or source_context. If found, reject.
    source_title = (trend.get("title") or "").lower()
    headline = (parsed.get("merch_headline") or "").lower()
    context = (parsed.get("source_context") or "").lower()

    def _verbatim_overlap(source, candidate, min_run=4):
        if not source or not candidate:
            return False
        source_words = source.split()
        candidate_words = candidate.split()
        for i in range(len(source_words) - min_run + 1):
            run = " ".join(source_words[i:i + min_run])
            if run in candidate:
                return True
        return False

    if _verbatim_overlap(source_title, headline) or _verbatim_overlap(source_title, context):
        print(f"⚠️ Enrichment rejected: verbatim overlap with source for '{trend.get('title', '')[:60]}'")
        print(f"   Headline: {headline[:80]}")
        print(f"   Context: {context[:80]}")
        return {}

    return parsed

# ---------------- Email Client Setup ----------------
def send_email(subject, html_body, attachment_path=None, to_emails=None, sender_name="Merch Scout"):

    api_key = os.getenv("BREVO_API_KEY")
    if not api_key:
        raise RuntimeError("BREVO_API_KEY not set")

    # Determine recipients
    if to_emails:
        recipients = to_emails
    else:
        recipients = TO_EMAILS

    configuration = sib_api_v3_sdk.Configuration()
    configuration.api_key["api-key"] = api_key

    api_client = sib_api_v3_sdk.ApiClient(configuration)
    api_instance = sib_api_v3_sdk.TransactionalEmailsApi(api_client)

    attachments = []

    if attachment_path:
        with open(attachment_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("utf-8")

        attachments.append({
            "content": encoded,
            "name": os.path.basename(attachment_path)
        })

    email = sib_api_v3_sdk.SendSmtpEmail(
        to=[{"email": FROM_EMAIL}],
        bcc=[{"email": e} for e in recipients],
        sender={"email": FROM_EMAIL, "name": sender_name},
        subject=subject,
        html_content=html_body,
        attachment=attachments if attachments else None
    )

    api_instance.send_transac_email(email)

def send_failure_email(error: Exception):
    """Send an alert email to the developer if the main pipeline fails."""
    from_email = "gary_freshour@hotmail.com"
    to_emails = ["garyfreshour@gmail.com", "gary_freshour@hotmail.com"]
    subject = "⚠️ Merch Scout Pipeline Failed"
    import traceback
    body = f"""
    <p>The Merch Scout pipeline failed to execute.</p>
    <p><strong>Error:</strong></p>
    <pre>{html.escape(str(error))}</pre>
    <p><strong>Traceback:</strong></p>
    <pre>{html.escape(traceback.format_exc())}</pre>
    """

    try:
        api_key = os.getenv("BREVO_API_KEY")
        if not api_key:
            print("⚠️ BREVO_API_KEY not set. Cannot send failure email.")
            return

        configuration = sib_api_v3_sdk.Configuration()
        configuration.api_key["api-key"] = api_key
        api_client = sib_api_v3_sdk.ApiClient(configuration)
        api_instance = sib_api_v3_sdk.TransactionalEmailsApi(api_client)

        email = sib_api_v3_sdk.SendSmtpEmail(
            to=[{"email": e} for e in to_emails],
            sender={"email": from_email, "name": "Merch Scout Alert"},
            subject=subject,
            html_content=body
        )

        api_instance.send_transac_email(email)
        print("✅ Failure email sent successfully.")

    except Exception as e:
        print(f"❌ Failed to send failure email: {e}")

# For sending Tier 1 Emails
def send_tier1_email(to_email=None, date_str=None, email_body=None):

    recipients = to_email if to_email else TO_EMAILS

    send_email(
        to_emails=recipients,
        subject=f"☕ Merch Scout — {date_str}",
        html_body=email_body,
        sender_name="Merch Scout"
    )

# For sending Tier 2 Emails
def send_tier2_email(to_email=None, date_str=None, email_body=None, pdf_path=None):

    recipients = to_email if to_email else TO_EMAILS

    send_email(
        to_emails=recipients,
        subject=f"☕ Merch Scout Builder — {date_str}",
        html_body=email_body,
        attachment_path=pdf_path,
        sender_name="Merch Scout Builder"
    )

def _render_subreddit_section(log):
    """
    Builds the 'Subreddits Today' HTML section: anchors, rotating, and a
    per-sub row of fetched → gate0 → qualified → final (Top 5 / Watchlist).
    """
    anchors = log.get("anchors") or []
    rotating = log.get("rotating_today") or []

    fetched = log.get("by_sub_fetched") or {}
    gate0 = log.get("by_sub_gate0") or {}
    qualified = log.get("by_sub_qualified") or {}
    top5 = log.get("by_sub_top5") or {}
    watch = log.get("by_sub_watchlist") or {}

    # Every sub that was fetched should appear, in anchors-then-rotating order.
    ordered = list(anchors) + list(rotating)
    # Safety: include any sub in the tallies that wasn't in the anchor/rotating
    # lists (e.g. RSS fallback, or a sub that errored before the list was captured).
    for sub in (fetched.keys() | gate0.keys() | qualified.keys()):
        if sub not in ordered:
            ordered.append(sub)

    rows = []
    for sub in ordered:
        key = sub.lower()
        f = fetched.get(key, 0)
        g = gate0.get(key, 0)
        q = qualified.get(key, 0)
        t5 = top5.get(key, 0)
        w = watch.get(key, 0)
        final = t5 + w

        tag = ""
        if sub in anchors:
            tag = " (anchor)"
        elif sub in rotating:
            tag = " (rotating)"

        rows.append(
            f"<li><b>r/{sub}</b>{tag} — {f} fetched → {g} gate0 → "
            f"{q} qualified → {final} in email "
            f"({t5} Top 5, {w} Watchlist)</li>"
        )

    if not rows:
        return "<h3>Subreddits Today</h3><p>— no subreddit data captured —</p>"

    html_out = [
        "<h3>Subreddits Today</h3>",
        f"<p><b>Anchors ({len(anchors)}):</b> "
        f"{', '.join(anchors) if anchors else 'none'}</p>",
        f"<p><b>Rotating ({len(rotating)}):</b> "
        f"{', '.join(rotating) if rotating else 'none'}</p>",
        "<ul>",
        *rows,
        "</ul>",
    ]
    return "\n".join(html_out)


def build_log_email(log, runtime):
    subreddit_section = _render_subreddit_section(log)
    return f"""
    <h2>📊 Merch Scout Pipeline Health</h2>

    <h3>Source Health</h3>
    <ul>
        <li>Apify Reddit: {log.get('apify_count', 0)}
            {'❌ FAILED' if log.get('apify_failed') else '✅'}
        </li>

        <li>Apify empty subs: {', '.join(log.get('apify_empty_subs', [])) or 'none'}</li>
        <li>Apify failed subs: {', '.join(log.get('apify_failed_subs', [])) or 'none'}</li>

        <li>RSS Reddit: {log.get('reddit_rss_count', 0)}
            {'(used)' if log.get('reddit_rss_used') else ''}
            {'❌ FAILED' if log.get('reddit_rss_failed') else ''}
        </li>

        <li>Google: {log.get('google_count', 0)}
            {'❌ FAILED' if log.get('google_failed') else '✅'}
        </li>
        
        <li>TikTok: {log.get('tiktok_count', 0)} (disabled)</li>
        <li>Substack: {log.get('substack_count', 0)} (disabled)</li>
        <li>Pinterest: {log.get('pinterest_count', 0)} (disabled)</li>
    </ul>

    <h3>Pipeline Funnel</h3>
    <ul>
        <li>Total Raw: {log.get('total_raw')}</li>
        <li>After Dedupe: {log.get('after_dedupe')}</li>
        <li>After History Filter: {log.get('after_history')}</li>

        <li>Gate 0 Passed: {log.get('gate0_passed')}</li>
        <li>Gate 0 Removed: {log.get('gate0_removed')}</li>

        <li>Thin-Title Removed: {log.get('thin_removed', 0)}</li>

        <li>Viability Removed: {log.get('viability_removed')}</li>

        <li>After Sniff: {log.get('after_sniff')}</li>

        <li>Commercial Removed: {log.get('commercial_removed')}</li>

        <li>Final Top 5: {log.get('final_top5')}</li>
        <li>Final Watchlist: {log.get('final_watchlist')}</li>
    </ul>

    {subreddit_section}

    <h3>AI Expansion</h3>
    <ul>
        <li>Triggered: {log.get('ai_triggered')}</li>
        <li>After AI Expansion: {log.get('after_ai', 0)}</li>
        <li>Synthetic Filler Added: {log.get('synthetic_count', 0)}</li>
    </ul>

    <h3>Runtime</h3>
    <p>{runtime:.2f} seconds</p>
    """

# ---------------- MAIN ----------------
def run():
    import time
    start_time = time.time()

    log = {
        # ---------- SOURCE HEALTH ----------
        "apify_count": 0,
        "apify_failed": False,
        "apify_empty_subs": [],
        "apify_failed_subs": [],

        "reddit_rss_count": 0,
        "reddit_rss_used": False,
        "reddit_rss_failed": False,

        "tiktok_count": 0,
        "tiktok_failed": False,

        "substack_count": 0,
        "substack_failed": False,

        "google_count": 0,
        "google_failed": False,

        "pinterest_count": 0,
        "pinterest_failed": False,

        # ---------- PIPELINE COUNTS ----------
        "total_raw": 0,
        "after_dedupe": 0,
        "after_history": 0,

        "gate0_passed": 0,
        "gate0_removed": 0,
        "thin_removed": 0,

        "viability_removed": 0,

        "after_sniff": 0,
        "commercial_removed": 0,

        "final_top5": 0,
        "final_watchlist": 0,

        # ---------- PER-SUBREDDIT BREAKDOWN ----------
        "anchors": [],
        "rotating_today": [],
        "by_sub_fetched": {},
        "by_sub_gate0": {},
        "by_sub_qualified": {},
        "by_sub_top5": {},
        "by_sub_watchlist": {},

        # ---------- AI ----------
        "ai_triggered": False,
        "after_ai": 0
    }
    print("☕ Generating Daily Merch Ideas (Semi-AI MVP)…")

    print("☕ Fetching trends from Reddit and TikTok…")
    #raw_reddit_trends = get_reddit_trends(client)
    
    # --- REDDIT FETCHING (APIFY WITH RSS FALLBACK) ---
    raw_reddit_trends = []

    try:
        raw_reddit_trends, apify_health = get_reddit_trends_apify()
        log["apify_count"] = len(raw_reddit_trends)
        log["apify_empty_subs"] = apify_health.get("empty_subs", [])
        log["apify_failed_subs"] = apify_health.get("failed_subs", [])
        print(f"📊 Apify returned: {len(raw_reddit_trends)}")

        # Capture today's anchor / rotating split for the run summary.
        try:
            from trends_reddit_apify import ANCHOR_SUBS, get_todays_subreddits
            todays_subs = get_todays_subreddits()
            log["anchors"] = list(ANCHOR_SUBS)
            log["rotating_today"] = [s for s in todays_subs if s not in ANCHOR_SUBS]
        except Exception as _e:
            print(f"⚠️ Could not capture subreddit rotation for log: {_e}")
    except Exception as e:
        print(f"⚠️ Apify failed completely: {e}")
        log["apify_failed"] = True

    # Fall back to RSS if Apify failed or returned an empty list
    if not raw_reddit_trends:
        print("🔁 Apify empty or failed — falling back to RSS")
        try:
            log["reddit_rss_used"] = True
            raw_reddit_trends = get_reddit_trends_rss()
            log["reddit_rss_count"] = len(raw_reddit_trends)
            print(f"📊 Reddit RSS returned: {len(raw_reddit_trends)}")
        except Exception as e:
            print(f"⚠️ Reddit RSS failed completely: {e}")
            log["reddit_rss_failed"] = True
            raw_reddit_trends = []
    #try:
    #    raw_reddit_trends = get_reddit_trends_apify()

    #    log["apify_count"] = len(raw_reddit_trends)

    #    print(f"📊 Apify returned: {len(raw_reddit_trends)}")

    #    if not raw_reddit_trends:
    #        print("🔁 Apify empty — falling back to RSS")

    #        log["reddit_rss_used"] = True

    #        raw_reddit_trends = get_reddit_trends_rss()

    #        log["reddit_rss_count"] = len(raw_reddit_trends)

    #        print(f"📊 Reddit RSS returned: {len(raw_reddit_trends)}")

    #except Exception as e:
    #    print(f"⚠️ Apify failed completely: {e}")

    #    log["apify_failed"] = True

    #    try:
    #        log["reddit_rss_used"] = True

    #        raw_reddit_trends = get_reddit_trends_rss()

    #        log["reddit_rss_count"] = len(raw_reddit_trends)

    #        print(f"📊 Reddit RSS returned: {len(raw_reddit_trends)}")

    #    except Exception:
    #        log["reddit_rss_failed"] = True
    #        raw_reddit_trends = []
    
    #try:
    #    trends_tiktok = get_tiktok_trends()
    #    log["tiktok_count"] = len(trends_tiktok)
    #except Exception as e:
    #    print(f"⚠️ TikTok scraper failed completely: {e}")
    #    log["tiktok_failed"] = True
    trends_tiktok = []
    
    #Get substrack trends
    #try:
    #    substack_trends = get_substack_trends(client)
    #    log["substack_count"] = len(substack_trends)

    #except Exception as e:
    #    print(f"⚠️ Substack failed: {e}")
    #    log["substack_failed"] = True
    #    substack_trends = []
    
    #print(f"📊 Substack trends fetched: {len(substack_trends)}")
    
    substack_trends = []

    try:
        google_trends = get_daily_trends()
        log["google_count"] = len(google_trends)
    except Exception as e:
        print(f"⚠️ Google rss feed scraper failed completely: {e}")
        log["google_failed"] = True
        google_trends = []

    # --- PINTEREST DISABLED ---
    # Actors are failing to return save counts. Relying on Reddit for now.
    # try:
    #     pinterest_trends = get_pinterest_trends()
    #     log["pinterest_count"] = len(pinterest_trends)
    # except Exception as e:
    #     print(f"⚠️ Pinterest scraper failed: {e}")
    #     log["pinterest_failed"] = True
    #     pinterest_trends = []

    pinterest_trends = []
    

    all_raw_trends = (
        raw_reddit_trends
        + trends_tiktok
        + substack_trends
        + google_trends
        + pinterest_trends
    )

    log["total_raw"] = len(all_raw_trends)
    #raw_x_trends = get_x_trends(client)

    # Combine both sources
    print(f"📊 Total raw trends before Gate 0: {len(all_raw_trends)}")

    print(f"📊 Raw trends collected: {len(all_raw_trends)}")

    # Dedup and ensure trends are not from the last report
    all_raw_trends = dedupe_trends(all_raw_trends)
    log["after_dedupe"] = len(all_raw_trends)
    print(f"📊 After internal dedupe: {len(all_raw_trends)}")

    # Tag every trend with its evidence class BEFORE any filtering
    for t in all_raw_trends:
        t["source_evidence"] = build_source_evidence(t)

    # Quick visibility into evidence mix
    from collections import Counter
    class_counts = Counter(
        t["source_evidence"]["class"] for t in all_raw_trends
    )
    print(f"📊 Evidence mix: {dict(class_counts)}")

    all_raw_trends = remove_recent_trends(all_raw_trends)
    log["after_history"] = len(all_raw_trends)
    print(f"📊 After history filter: {len(all_raw_trends)}")

    num_raw_trends = len(all_raw_trends)  # count of all trends for email

    # Per-sub tallies for the run summary
    from collections import Counter as _PerSub
    log["by_sub_fetched"] = dict(_PerSub(
        (t.get("subreddit") or "?").lower() for t in all_raw_trends
        if t.get("source") == "reddit"
    ))

    # ----------------------------
    # Tier 0 — Productability Gate
    # ----------------------------
    print("🛡 Running Tier 0 Productability Gate on all trends…")
    gate_passed_trends = []
    for trend in all_raw_trends:
        gated = run_productability_gate(trend, client)
        if gated:
            gate_passed_trends.append(gated)
        else:
            print(f"   🚫 Gate 0 reject: '{trend.get('title', '')[:80]}'")

    print(f"✅ {len(gate_passed_trends)} trends passed Gate 0")
    log["gate0_passed"] = len(gate_passed_trends)

    # TEMP DIAGNOSTIC — remove after tracing funnel attrition
    print("── DIAGNOSTIC: Gate 0 survivors ──")
    for t in gate_passed_trends:
        score = t.get("score") or 0
        print(f"   [gate0] score={score} :: {t.get('title', '')[:70]}")

    # Per-sub tally so anchor ranking is data-driven, not eyeballed
    from collections import Counter as _Counter
    _gate0_by_sub = _Counter(
        (t.get("subreddit") or "?").lower() for t in gate_passed_trends
    )
    
    print(f"   [gate0-by-sub] {dict(_gate0_by_sub)}")
    log["by_sub_gate0"] = dict(_gate0_by_sub)

    log["gate0_removed"] = (
        log["after_history"] - len(gate_passed_trends)
    )

    print(f"❌ Gate 0 removed: {log['gate0_removed']}")

    # ----------------------------
    # 🚫 Thin-title filter (post-Gate 0)
    # ----------------------------
    # Drop structurally thin titles AFTER Gate 0 so Gate 0 sees the
    # full pool (and can use engagement context), but thin titles
    # don't survive into enrichment.
    thin_filtered = []
    thin_rejected = 0
    for t in gate_passed_trends:
        is_valid, reason = is_thin_title(t.get("title", ""))
        if is_valid:
            thin_filtered.append(t)
        else:
            thin_rejected += 1
            print(f"   🚫 Thin reject: '{t.get('title','')}' ({reason})")

    print(f"📊 Thin-title filter removed: {thin_rejected}")
    gate_passed_trends = thin_filtered
    log["thin_removed"] = thin_rejected

    # TEMP DIAGNOSTIC — remove after tracing funnel attrition
    print("── DIAGNOSTIC: after thin filter ──")
    for t in gate_passed_trends:
        score = t.get("score") or 0
        print(f"   [thin]  score={score} :: {t.get('title', '')[:70]}")

    _thin_by_sub = _Counter(
        (t.get("subreddit") or "?").lower() for t in gate_passed_trends
    )
    print(f"   [thin-by-sub] {dict(_thin_by_sub)}")

    # ----------------------------
    # 🤖 AI Expansion (ONLY IF LOW VOLUME)
    # ----------------------------
    MIN_TRENDS_AFTER_GATE0 = 20

    if len(gate_passed_trends) < MIN_TRENDS_AFTER_GATE0:
        print(f"⚠️ Only {len(gate_passed_trends)} trends after Gate 0 — expanding with AI...")
        log["ai_triggered"] = True

        ai_trends = expand_trends_with_ai(client, gate_passed_trends)

        # Run Gate 0 on AI-generated trends too
                # Run Gate 0 on AI-generated trends too
        ai_trends_filtered = []
        for trend in ai_trends:
            gated = run_productability_gate(trend, client)
            if gated:
                # Mark as synthetic BEFORE it enters the pool
                gated["synthetic"] = True
                gated["source_evidence"] = build_source_evidence(gated)
                ai_trends_filtered.append(gated)

        # Extend the pool ONCE, after the loop finishes
        gate_passed_trends.extend(ai_trends_filtered)

        synthetic_count = sum(
            1 for t in gate_passed_trends
            if t.get("source_evidence", {}).get("class") == "synthetic"
        )

        print(f"📊 After AI expansion: {len(gate_passed_trends)} trends "
              f"({synthetic_count} synthetic)")
        log["after_ai"] = len(gate_passed_trends)
        log["synthetic_count"] = synthetic_count

    # Use gate_passed_trends going forward
    trends = gate_passed_trends

    if not trends:
        print("⚠️ No trends passed Tier 0. Exiting run.")

        # Fire an alert ONLY when the sources themselves failed (we're blind),
        # not when trends arrived but got filtered out (that's a quality
        # outcome, and it's already visible in the run-summary email).
        sources_dead = (
            log.get("apify_count", 0) == 0
            and log.get("reddit_rss_count", 0) == 0
        )

        if sources_dead:
            try:
                runtime = time.time() - start_time
                log_email = build_log_email(log, runtime)
                send_email_simple(
                    subject="🚨 Merch Scout: ALL SOURCES FAILED (0 trends)",
                    html_body=(
                        "<p><strong>Every trend source returned zero results.</strong></p>"
                        "<p>Likely causes: Apify billing/credit exhausted, "
                        "Reddit blocking the RSS fallback, or a genuine "
                        "outage. The pipeline is effectively blind.</p>"
                        + log_email
                    )
                )
            except Exception as alert_err:
                print(f"⚠️ Could not send source-failure alert: {alert_err}")
        else:
            print("ℹ️ Sources returned data but nothing passed filters — "
                  "no alert sent (see run summary).")

        return

    # ----------------------------
    # 1 Score viability FIRST
    # ----------------------------
    for t in trends:
        t["viability"] = score_trend(t)

    # ----------------------------
    # 2 Filter High / Medium
    # ----------------------------
    before_filter = len(trends)

    trends = [
        t for t in trends
        if t.get("viability") in ["High", "Medium"]
    ]

    removed_count = before_filter - len(trends)

    print(f"📉 Removed {removed_count} trends during viability filter")

    log["viability_removed"] = removed_count

    # ----------------------------
    # 3 Sort by viability
    # ----------------------------
    trends.sort(
        key=lambda t: {"High": 1, "Medium": 2}[t["viability"]]
    )

    # ----------------------------
    # Sniff scoring helpers
    # ----------------------------
    def sniff_score(t):
        sniff = t.get("tier2_sniff") or {}
        return sniff.get("sniff_score", sniff.get("commercial_score", 0))

    # ----------------------------
    # 4 Run sniff tests on ALL viable trends
    # ----------------------------
    print(f"🧪 Running sniff tests on {len(trends)} candidates...")

    for trend in trends:
        trend["tier2_sniff"] = run_tier2_sniff(trend, client)
    
    print(f"📊 Trends after sniff test: {len(trends)}")
    log["after_sniff"] = len(trends)

    # TEMP DIAGNOSTIC — remove after tracing funnel attrition
    print("── DIAGNOSTIC: after sniff (pre-commercial-filter) ──")
    for t in trends:
        score = t.get("score") or 0
        cs = t.get("tier2_sniff", {}).get("commercial_score", "?")
        print(f"   [sniff] score={score} cs={cs} :: {t.get('title', '')[:70]}")

    _sniff_by_sub = _Counter(
        (t.get("subreddit") or "?").lower() for t in trends
    )
    print(f"   [sniff-by-sub] {dict(_sniff_by_sub)}")

    # --------------------------------
    # NORMALIZE NUMERIC SCORES (FIXED SCALE)
    # --------------------------------
    for trend in trends:
        sniff = trend.get("tier2_sniff") or {}

        # ---- SCORE NORMALIZATION ----
        raw_score = (
            sniff.get("sniff_score")
            or sniff.get("commercial_score")
            or 0
        )

        try:
            raw_score = float(raw_score)
        except:
            raw_score = 0

        # Convert 0–10 scale → 0–100
        if raw_score <= 10:
            score = int(raw_score * 10)
        else:
            score = int(raw_score)

        trend["commercial_score"] = score

        # ---- CONFIDENCE NORMALIZATION ----
        raw_conf = (
            trend.get("confidence_level")
            or sniff.get("confidence_level")
            or sniff.get("confidence")
            or 0
        )

        try:
            raw_conf = float(raw_conf)
        except:
            raw_conf = 0

        # Handle 0–1, 0–10, or 0–100
        if raw_conf <= 1:
            confidence = int(raw_conf * 100)
        elif raw_conf <= 10:
            confidence = int(raw_conf * 10)
        else:
            confidence = int(raw_conf)

        trend["confidence_level"] = confidence

    # ----------------------------
    # 5 Filter weak commercial signals
    # ----------------------------
    trends = [
        t for t in trends
        if t.get("commercial_score", 0) >= 40
    ]

    log["commercial_removed"] = (
        log["after_sniff"] - len(trends)
    )

    print(f"❌ Removed by commercial score: {log['commercial_removed']}")

    # TEMP DIAGNOSTIC — remove after tracing funnel attrition
    print("── DIAGNOSTIC: after commercial filter ──")
    for t in trends:
        score = t.get("score") or 0
        cs = t.get("commercial_score", "?")
        print(f"   [comm]  score={score} cs={cs} :: {t.get('title', '')[:70]}")

    _comm_by_sub = _Counter(
        (t.get("subreddit") or "?").lower() for t in trends
    )
    
    print(f"   [comm-by-sub] {dict(_comm_by_sub)}")
    log["by_sub_qualified"] = dict(_comm_by_sub)

    if not trends:
        print("⚠️ No strong trends found after sniff filtering.")
        return

    num_trends_qualified = len(trends)    # trends that made pdf and html

    # ----------------------------
    # 6 Rank by commercial strength (weighted)
    # ----------------------------
    def weighted_score(t):
        """
        Base score. The sniff has been removed — it's title-only and
        cannot see engagement, so its judgments are systematically
        wrong about trend strength. It stays in the pipeline for
        FILTERING (commercial_score >= 40 threshold) but not ranking.

        The ranking is now driven by evidence_strength (in
        final_rank_score) and the enrichment signal_bonus.
        """
        headline = (
            t.get("ai_enrichment", {})
            .get("merch_headline", "")
        )

        generic_penalty = generic_phrase_penalty(headline)

        # Minimal base. Everything meaningful comes from evidence_bonus
        # and signal_bonus in final_rank_score.
        return -generic_penalty

    trends.sort(key=weighted_score, reverse=True)

    # ----------------------------
    # 7 FULL AI ENRICHMENT (UNIFIED)
    # ----------------------------

    print("🧠 Running unified enrichment on all qualified trends...")

    enriched_trends = []

    for idx, trend in enumerate(trends, 1):

        print(f"🧠 Enriching Trend {idx}/{len(trends)}...")

        enrichment = enrich_top5_with_ai(trend)

        if not enrichment:
            print(f"⚠️ Skipping failed enrichment: {trend['title']}")
            print(f"   Reason: empty response or JSON parse error. (Check raw API logs)")
            continue

        # A trend with no trend_signals can't be ranked or displayed meaningfully.
        # (Seen Dec 29: "Undertrained and Overworked" had TREND_SIGNALS: None,
        # got a neutral sig bonus, scraped into Top 5, and rendered all-Low.)
        # Missing/empty signals = no evidence → drop it here.
        _sig = enrichment.get("trend_signals")
        if not isinstance(_sig, dict) or not any(
            _sig.get(k) not in (None, "") for k in (
                "merch_potential", "memetic_variations", "cross_platform_spread"
            )
        ):
            print(f"⚠️ Skipping enrichment with missing trend_signals: {trend['title']}")
            continue

        # For synthetic trends, override source_context with a fixed string.
        # The AI has no real source to paraphrase, so we hardcode honesty.
        if trend.get("synthetic", False):
            enrichment["source_context"] = (
                "Speculative angle. No direct source signal."
            )

        # ---- ARTWORK PROMPT RED-FLAG CHECK ----
        # Scan for words that indicate the model produced a scene or
        # mockup instead of an isolated merch graphic. If found, append
        # a corrective suffix rather than rejecting the whole enrichment.
        RED_FLAG_TERMS = [
            "scene",
            "landscape",
            "photograph",
            "mockup",
            "product shot",
            "realistic",
        ]
        artwork_prompt = (enrichment.get("ai_artwork_prompt") or "").lower()

        flagged = []
        for term in RED_FLAG_TERMS:
            if term in artwork_prompt:
                idx = artwork_prompt.find(term)
                before = artwork_prompt[max(0, idx - 15):idx]
                if (
                    "no " not in before
                    and "without " not in before
                    and "not " not in before
                ):
                    flagged.append(term)

        if flagged:
            print(
                f"⚠️ Artwork prompt for '{trend.get('title', '')[:40]}' "
                f"contains scene-like terms: {flagged}. "
                f"Appending corrective suffix."
            )
            enrichment["ai_artwork_prompt"] = (
                (enrichment.get("ai_artwork_prompt") or "").rstrip(".") +
                ". Isolated graphic on transparent background. "
                "No scene, no landscape, no background, no room. "
                "No mockup, no product photography, no model. "
                "No frame, no border. Designed as a centered chest "
                "graphic for a t-shirt."
            )

        trend["ai_enrichment"] = enrichment

        # --------------------------------
        # STRONGER FINAL RANKING SIGNALS
        # --------------------------------

        signals = enrichment.get("trend_signals", {}) or {}

        def _signal_to_bonus(value, weight=1.0):
            """
            Convert a signal value into a bonus (0-15 scale before weight).
            Handles numeric (0-100) and string (High/Medium/Low) formats.
            """
            if value is None or value == "":
                # Defensive fallback: if the AI forgot to include a signal,
                # give it a neutral 5.0 bonus instead of 0.0 so a JSON 
                # hiccup doesn't tank an otherwise good trend.
                return 5.0 * weight
            if isinstance(value, (int, float)):
                return (float(value) / 100.0) * 15.0 * weight
            v = str(value).lower()
            if "high" in v or "strong" in v:
                return 15.0 * weight
            if "medium" in v or "moderate" in v:
                return 7.0 * weight
            if "low" in v or "weak" in v:
                return 0.0
            try:
                return (float(v) / 100.0) * 15.0 * weight
            except ValueError:
                return 0.0

        signal_bonus = (
            _signal_to_bonus(signals.get("merch_potential"), weight=1.2) +
            _signal_to_bonus(signals.get("memetic_variations"), weight=0.9) +
            _signal_to_bonus(signals.get("cross_platform_spread"), weight=0.5)
        )

        risk = str(enrichment.get("risk_level", "")).lower()

        risk_penalty = 0

        if "high" in risk:
            risk_penalty = 10
        elif "medium" in risk:
            risk_penalty = 5

        # ---- IP RISK PENALTY ----
        # The sniff already classifies ip_risk (none/moderate/high).
        # We use it as a soft penalty because trademarked merch is a
        # legal liability, not just a quality issue.
        # "philadelphia 76ers" gets ip_risk=high → −30, dropping it out of Top 5.
        sniff_for_ip = trend.get("tier2_sniff") or {}
        ip_risk = str(sniff_for_ip.get("ip_risk", "")).lower()

        ip_penalty = 0
        if ip_risk == "high":
            ip_penalty = 30
        elif ip_risk == "moderate":
            ip_penalty = 15

        headline = (
            enrichment.get("merch_headline")
            or trend.get("title", "")
        )

        generic_penalty = generic_phrase_penalty(headline)

                # ---- SOURCE EVIDENCE BONUS/PENALTY ----
        evidence = trend.get("source_evidence", {}) or {}
        evidence_class = evidence.get("class", "unknown")
        evidence_strength = evidence.get("strength", 0)

        # Synthetic trends take a structural hit so they can't outrank
        # real cultural evidence. They can still fill the Watchlist.
        if evidence_class == "synthetic":
            evidence_bonus = -25
        else:
            class_weight = {
                "crowd": 1.0,
                "velocity": 0.9,
                "editorial": 0.8,
                "search": 0.7,
                "unknown": 0.0,
            }.get(evidence_class, 0.0)

            # Evidence strength is now the primary ranking signal.
            # Range 0-60 gives meaningful separation between a
            # 500-upvote post and a 25,000-upvote post.
            evidence_bonus = (evidence_strength / 100) * 60 * class_weight

        trend["final_rank_score"] = (
            weighted_score(trend)
            + signal_bonus
            - risk_penalty
            - generic_penalty
            + evidence_bonus
            - ip_penalty
        )

        enriched_trends.append(trend)

        # TEMP DIAGNOSTIC — remove after tracing ranking
        ws = weighted_score(trend)
        print(
            f"✅ Enriched: {trend['title'][:60]} "
            f"(Final: {trend['final_rank_score']:.2f} | "
            f"base: {ws:.2f} | "
            f"sig: {signal_bonus:.2f} | "
            f"ev: {evidence_bonus:.2f} | "
            f"ip: {-ip_penalty} | "
            f"risk: {-risk_penalty})"
        )

    if not enriched_trends:
        print("⚠️ No enriched trends available.")
        return

    # Drop any trend that scored Low on ALL key signals (numeric <= 30).
    # Runs AFTER enrichment because trend_signals only exist by then.
    filtered_enriched = []
    for t in enriched_trends:
        signals = t.get("ai_enrichment", {}).get("trend_signals", {}) or {}

        def _is_low(val):
            if val is None or val == "":
                return None  # unknown
            try:
                return float(val) <= 30
            except (TypeError, ValueError):
                return str(val).lower() in ("low", "weak")

        keys = ("merch_potential", "memetic_variations", "cross_platform_spread")
        lows = [_is_low(signals.get(k)) for k in keys]

        # Keep if any key is not Low, or if a key is missing/unknown
        if all(v is True for v in lows if v is not None) and any(v is not None for v in lows):
            print(f"   🚫 Dropped all-low trend: '{t.get('title', '')[:50]}'")
        else:
            filtered_enriched.append(t)

    enriched_trends = filtered_enriched

    # ----------------------------
    # FINAL SORT AFTER ENRICHMENT
    # ----------------------------

    enriched_trends.sort(
        key=lambda t: t.get("final_rank_score", 0),
        reverse=True
    )

    # ----------------------------
    # FINAL STRATIFICATION
    # ----------------------------

    # 1. Split by evidence class first.
    # Synthetic trends are only allowed into Watchlist.
    real_trends = [
        t for t in enriched_trends
        if t.get("source_evidence", {}).get("class") != "synthetic"
    ]
    synthetic_trends = [
        t for t in enriched_trends
        if t.get("source_evidence", {}).get("class") == "synthetic"
    ]

    # 2. Calculate limits.
    base_top5_limit = 1 if TEST_MODE else 5
    base_watchlist_limit = 1 if TEST_MODE else 15
    
    # If we don't have enough real trends to fill Top 5, drop the limit.
    # Don't force a Top 5 if only 2 things passed enrichment.
    actual_top5_limit = min(base_top5_limit, len(real_trends))

    # 3. Quality-gated diverse Top 5 selection.
    #
    # Walk the score-sorted real_trends. Take the best item unconditionally,
    # then for each remaining slot prefer the best item from an unrepresented
    # subreddit — but only if it scores within DIVERSITY_BAND of the best
    # remaining item overall. Otherwise fall back to the best remaining item.
    #
    # DIVERSITY_BAND = 0.85 means a new-sub candidate must score at least
    # 85% of the best remaining candidate to earn the slot. Tighten toward
    # 1.0 for stricter quality; loosen toward 0.7 for more diversity.
    DIVERSITY_BAND = 0.85

    def select_diverse_top5(pool, limit):
        if limit <= 0:
            return [], pool

        selected = []
        remaining = list(pool)  # already sorted by final_rank_score desc
        seen_subs = set()

        while remaining and len(selected) < limit:
            best_overall = remaining[0]
            best_overall_score = best_overall.get("final_rank_score", 0)

            # On the first pick, or if the best overall is already a new sub,
            # just take it.
            best_sub = (best_overall.get("subreddit") or "").lower()
            if not selected or (best_sub and best_sub not in seen_subs):
                pick = best_overall
            else:
                # Find the best candidate from an unrepresented sub that
                # clears the quality band.
                threshold = best_overall_score * DIVERSITY_BAND
                pick = None
                for candidate in remaining[1:]:
                    cand_sub = (candidate.get("subreddit") or "").lower()
                    cand_score = candidate.get("final_rank_score", 0)
                    if cand_sub and cand_sub not in seen_subs and cand_score >= threshold:
                        pick = candidate
                        break
                if pick is None:
                    # No new-sub candidate clears the band — take best overall.
                    pick = best_overall

            selected.append(pick)
            remaining.remove(pick)
            pick_sub = (pick.get("subreddit") or "").lower()
            if pick_sub:
                seen_subs.add(pick_sub)

        return selected, remaining

    top5, remaining_after_top5 = select_diverse_top5(real_trends, actual_top5_limit)

    # Watchlist: prefer real trends first, pad with synthetics only if needed.
    watchlist_real = remaining_after_top5
    
    # Pad with synthetics ONLY if real trends are extremely thin.
    # On a healthy day, Watchlist should be 100% real trends.
    # We only pad to 5 items total. If we have 3 real trends, we add 2
    # synthetics. If we have 10 real trends, we add 0 synthetics.
    MIN_ITEMS_IN_WATCHLIST = 5
    remaining_slots = max(0, MIN_ITEMS_IN_WATCHLIST - len(watchlist_real))
    
    # Only take synthetics that actually scored above negative (optional, 
    # but good to avoid completely broken ones)
    valid_synthetics = [t for t in synthetic_trends if t.get("final_rank_score", 0) > -20]
    watchlist_synthetic = valid_synthetics[:remaining_slots]

    watchlist = watchlist_real + watchlist_synthetic

    # Apply report tier labels
    for t in top5:
        t["report_tier"] = "Top 5"

    for t in watchlist:
        t["report_tier"] = "Watchlist"

    print(f"📊 Final Top5 size: {len(top5)}")
    print(f"📊 Final Watchlist size: {len(watchlist)}")
    print(f"📊 Top5 evidence: {[t.get('source_evidence', {}).get('class') for t in top5]}")
    print(f"📊 Watchlist evidence: {[t.get('source_evidence', {}).get('class') for t in watchlist]}")
    print(f"📊 Top5 strengths: {[t.get('source_evidence', {}).get('strength') for t in top5]}")
    print(f"📊 Top5 subreddits: {[(t.get('subreddit') or '?') for t in top5]}")
    print(f"📊 Top5 scores: {[round(t.get('final_rank_score', 0), 1) for t in top5]}")

    
    log["final_top5"] = len(top5)
    log["final_watchlist"] = len(watchlist)

    log["by_sub_top5"] = dict(_PerSub(
        (t.get("subreddit") or "?").lower() for t in top5
    ))
    log["by_sub_watchlist"] = dict(_PerSub(
        (t.get("subreddit") or "?").lower() for t in watchlist
    ))
    
    # ----------------
    # Prepare output
    # ----------------
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    html_path = os.path.join(OUTPUT_DIR, f"daily_merch_{today}.html")
    pdf_path = html_path.replace(".html", ".pdf")
    json_path = os.path.join(OUTPUT_DIR, f"daily_merch_{today}.json")

    # Save JSON
    final_trends = top5 + watchlist # + early

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(final_trends, f, indent=2, ensure_ascii=False)


    print("📬 Sending Tier 1 email (with NO attachment)…")
    tier1_email_body = generate_tier1_email(
        date_str=today,
        trends=top5[:1],               # free tier: one fully-enriched trend
        watchlist=watchlist[:2],       # unused by Tier 1 template, kept for signature
        watchlist_total=len(watchlist),
        total_raw_trends=num_raw_trends,
        total_trends_qualified=num_trends_qualified
    )

    MAX_WATCHLIST_EMAIL = 8

    print("📬 Sending Tier 2 email (with attachment)…")
    tier2_email_body = generate_tier2_email(
        date_str=today,
        trends=top5[:3],
        watchlist=watchlist[:MAX_WATCHLIST_EMAIL],
        watchlist_total=len(watchlist),
        total_raw_trends=num_raw_trends,
        total_trends_qualified=num_trends_qualified
    )

    # Safety check
    if len(tier1_email_body) < 300:
        raise ValueError("Tier 1 email body unexpectedly short")
    if len(tier2_email_body) < 300:
        raise ValueError("Tier 1 email body unexpectedly short")


    pdf_trends = [normalize_for_pdf(t) for t in top5]
    pdf_watchlist = [normalize_for_pdf(t) for t in watchlist]

    print(f"PDF TOP 5 trends count: {len(pdf_trends)}")
    print(f"PDF Watchlist trends count: {len(pdf_watchlist)}")


    # =========================
    # Build HTML report to be converted to PDF
    # =========================
    html_lines = [
        "<html><head><meta charset='UTF-8'><title>Merch Scout Daily Brief</title>",
        "<style>",

        "body { font-family: Arial, Helvetica, sans-serif; background: #f4f6f8; color: #1f2933; padding: 40px; }",

        #/* Cover */
        ".cover { margin-bottom: 36px; }",
        ".brand { font-size: 34px; font-weight: 700; letter-spacing: -0.5px; color: #111827; }",
        ".subtitle { color: #6b7280; margin-top: 6px; font-size: 15px; }",
        ".meta { margin-top: 10px; font-size: 13px; color: #9ca3af; }",

        #/* Group Title */
        ".group-title { font-size: 18px; font-weight: 600; margin-bottom: 18px; color: #374151; }",

        #/* Trend Card */
        ".trend { background: #ffffff; border-radius: 12px; padding: 28px; margin-bottom: 32px; box-shadow: 0 6px 18px rgba(0,0,0,0.05); border: 1px solid #e5e7eb; page-break-inside: avoid; }",

        ".trend h2 { margin-top: 0; margin-bottom: 10px; font-size: 22px; color: #111827; }",

        #/* Section Styling */
        ".section { margin-top: 22px; padding-top: 12px; border-top: 1px solid #eef2f7; page-break-inside: avoid; }",
        ".niche-card { page-break-inside: avoid; }",
        ".section h3 { margin: 0 0 6px 0; font-size: 14px; letter-spacing: 0.5px; text-transform: uppercase; color: #4b5563; }",
        ".section p { margin: 0; font-size: 14px; line-height: 1.6; color: #374151; }",

        #/* Signals / Highlight Blocks */
        ".signals { background: #f9fafb; border-radius: 8px; padding: 14px; margin: 14px 0; border: 1px solid #eef2f7; }",

        #/* Box for the artistic promp */
        ".prompt-box { background: #f3f4f6; border: 1px solid #d1d5db; border-radius: 8px; padding: 14px; font-family: monospace; font-size: 12px; line-height: 1.7; color: #1f2937; white-space: pre-wrap; margin-top: 10px; }",
        
        #/* Niche Variations Card */
        ".niche-card { background: #f9fafb; border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; border: 1px solid #e5e7eb; }",
        ".niche-card strong { font-size: 14px; color: #111827; }",
        ".niche-meta { font-size: 13px; color: #4b5563; margin-top: 4px; line-height: 1.5; }",

        #/* Badges */
        ".badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }",
        ".badge-high { background: #e6f4ea; color: #1e7e34; }",
        ".badge-medium { background: #fff7e6; color: #a86b00; }",
        ".badge-low { background: #fdecea; color: #b42318; }",
        ".badge-neutral { background: #f3f4f6; color: #6b7280; }",

        #/* Trend Signals */
        ".signals-table { width: 100%; margin: 18px 0 24px 0; border-collapse: collapse; text-align: center; table-layout: fixed; }",
        ".signals-table th { font-size: 11px; letter-spacing: 0.8px; text-transform: uppercase; color: #666; padding-bottom: 6px; word-wrap: break-word;}",
        ".signals-table td { padding-top: 6px; width: 25%; }",
        
        #/* PDF Signal Badges */
        ".pdf-badge { display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; }",
        ".pdf-badge-high { background-color: #e6f4ea; color: #1e7e34; }",
        ".pdf-badge-medium { background-color: #fff7e6; color: #a86b00; }",
        ".pdf-badge-low { background-color: #fdecea; color: #b42318; }",
        ".pdf-badge-neutral { background-color: #f3f4f6; color: #6b7280; }",

        #/* Section Banner (Unified Top 5 + Watchlist) */
        ".section-banner { padding: 28px 20px; margin: 50px 0 30px 0; text-align: center; border-radius: 6px; }",
        ".section-banner-title { font-size: 22px; font-weight: bold; letter-spacing: 1px; text-transform: uppercase; margin-bottom: 6px; }",
        ".section-banner-subtitle { font-size: 13px; opacity: 0.9; }",

        #/* Top 5 Section Styling */
        ".top-section { background-color: #1f4e79; color: white; }",

        #/* Watchlist Section Styling */
        ".watchlist-section { background-color: #e9eef4; color: #1f2d3d; }",

        #/* Optional: Slight visual softening for watchlist cards */
        ".watchlist-trend { border-left: 4px solid #ccc; }",

        "</style></head><body>",

        "<div class='cover'>",
        "<div class='brand'>Merch Scout — Daily Trend Brief</div>",
        "<div class='subtitle'>Actionable merch opportunities filtered for commercial potential</div>",
        f"<div class='meta'>{today} • {len(top5)} top trends, {len(watchlist)} watchlist items</div>",
        
        # --- PAGE 1 FEEDBACK BANNER ---
        "<div style='margin-top: 24px; padding: 16px; background-color: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px; font-family: Arial, sans-serif;'>",
        "<p style='margin: 0 0 6px 0; font-size: 15px; color: #111827;'><strong>Was this drop useful?</strong></p>",
        "<p style='margin: 0; font-size: 13px; color: #4b5563; line-height: 1.5;'>",
        "Help us shape the next issue. <a href='https://tally.so/r/o9y2bV' style='color: #1e7e34; font-weight: bold; text-decoration: none;'>Leave a quick rating</a> or <a href='https://tally.so/r/o9y2bV' style='color: #1e7e34; font-weight: bold; text-decoration: none;'>suggest a tribe to scout next</a>.",
        "</p>",
        "</div>",
        # -------------------------------
        
        "</div>"
    ]

    #def pdf_signal_badge(level):
    #    try:
    #        level = float(level)
    #    except:
    #        level = 0

    #    # Convert numeric confidence → label
    #    if level >= 80:
    #        label = "High"
    #        color = "#16a34a"  # green
    #    elif level >= 60:
    #        label = "Medium"
    #        color = "#f59e0b"  # amber
    #    else:
    #        label = "Low"
    #        color = "#dc2626"  # red

    #    return f"<span style='color:{color}; font-weight:600'>{label}</span>"

    #def pdf_score_badge(score):
    #    try:
    #        score = int(score)
    #    except:
    #        return "<span class='badge badge-neutral'>—</span>"
    #    if score >= 75:
    #        return f"<span class='badge badge-high'>{score}</span>"
    #    elif score >= 50:
    #        return f"<span class='badge badge-medium'>{score}</span>"
    #    else:
    #        return f"<span class='badge badge-low'>{score}</span>"

    

    #def signal_badge(label):
    #    level = label.lower()

    #    if level == "high":
    #        cls = "badge-high"
    #    elif level == "medium":
    #        cls = "badge-medium"
    #    elif level == "low":
    #        cls = "badge-low"
    #    else:
    #        cls = "badge-neutral"

    #    return f"<span class='badge {cls}'>{label}</span>"
    trend_counter = 1
    # --------------------------
    # HEAVY ENRICHED TRENDS
    # --------------------------
    if top5:
        html_lines.append("""
            <div class="section-banner top-section">
                <div class="section-banner-title">Top 5 Plays Today</div>
                <div class="section-banner-subtitle">
                    Highest conviction. Deploy-ready merch opportunities.
                </div>
            </div>
            """)

        for t in pdf_trends:
            html_lines.append("<div class='trend'>")

            merch_headline = t.get("merch_headline", "")
            html_lines.append(f"<h2>{html.escape(merch_headline or f'Trend {trend_counter}')}</h2>")

            source_context = t.get("source_context", "")
            if source_context:
                html_lines.append(
                    f"<p style='font-size:12px; color:#6b7280; "
                    f"font-style:italic; margin-top:-4px; margin-bottom:12px;'>"
                    f"{html.escape(source_context)}</p>"
                )

            # Extracting the trend signals for Top 5
            signals = extract_display_signals(t)

            html_lines.append("<table class='signals-table'>")
            html_lines.append("<tr>")

            for label in signals.keys():
                html_lines.append(f"<th>{label}</th>")

            html_lines.append("</tr>")
            html_lines.append("<tr>")

            for value in signals.values():
                html_lines.append(f"<td>{format_pdf_badge(value)}</td>")

            html_lines.append("</tr>")
            html_lines.append("</table>")

            trend_counter += 1

            # -----------------------------------
            # Pull Strategic Fields
            # -----------------------------------
            core = t.get("core_insight", "")
            psych = t.get("buyer_psychology", "")
            audience = t.get("target_audience", "")
            primary_product = t.get("primary_product", "")
            secondary = ", ".join(t.get("secondary_products", []))
            design = t.get("design_direction", "")
            niches = t.get("niche_variations", [])
            diff = t.get("differentiation_strategy", "")
            risk = t.get("risk_level", "")
            priority = t.get("execution_priority", "")
            artwork_prompt = t.get("ai_artwork_prompt", "")

            # Gate 0
            sniff = t.get("tier2_sniff", {}) or {}
            sniff_reasoning = sniff.get("reasoning", {})

            # -----------------------------------
            # Niche Variations HTML
            # -----------------------------------
            niche_html = "<p>—</p>"
            if niches:
                niche_html = ""
                for n in niches:
                    niche_html += "<div class='niche-card'>"
                    niche_html += f"<strong>{html.escape(n.get('niche_name',''))}</strong><br>"

                    if n.get("subtext"):
                        niche_html += f"<div style='margin:4px 0; font-style:italic; color:#555;'>"
                        niche_html += html.escape(n.get("subtext"))
                        niche_html += "</div>"

                    niche_html += f"<div><strong>Design:</strong> {html.escape(n.get('design_notes',''))}</div>"
                    niche_html += f"<div><strong>Colors:</strong> {html.escape(n.get('color_palette',''))}</div>"
                    niche_html += f"<div><strong>Target:</strong> {html.escape(n.get('target_buyer',''))}</div>"
                    niche_html += "</div>"

            # -----------------------------------
            # Render Sections
            # -----------------------------------

            html_lines.extend([

                "<div class='section'><h3>Core Insight</h3></div>",
                f"<p>{html.escape(core or '—')}</p>",

                "<div class='section'><h3>Buyer Psychology</h3></div>",
                f"<p>{html.escape(psych or '—')}</p>",

                "<div class='section'><h3>Target Audience</h3></div>",
                f"<p>{html.escape(audience or '—')}</p>",

                "<div class='section'><h3>Primary Product</h3></div>",
                f"<p>{html.escape(primary_product or '—')}</p>",

                "<div class='section'><h3>Secondary Product Expansion</h3></div>",
                f"<p>{html.escape(secondary or '—')}</p>",

                "<div class='section'><h3>Design Direction</h3></div>",
                f"<p>{html.escape(design or '—')}</p>",

                "<div class='section'><h3>AI Artwork Prompt</h3></div>",
                f"<div class='prompt-box'>{html.escape(artwork_prompt or 'not available')}</div>",

                "<div class='section'><h3>🎨 Niche-Specific Variations (Where the Money Is)</h3></div>",
                niche_html,

                "<div class='section'><h3>Differentiation Strategy</h3></div>",
                f"<p>{html.escape(diff or '—')}</p>",

                "<div class='section'><h3>Execution Priority</h3></div>",
                f"<p>{html.escape(priority or '—')}</p>",

                "<div class='section'><h3>Risk Level</h3></div>",
                f"<p>{html.escape(risk or 'Not specified')}</p>",

            ])

            html_lines.append("</div>")  # end trend

        html_lines.append("</div>")  # end group

    # --------------------------
    # LIGHT ENRICHED WATCHLIST
    # --------------------------
    if watchlist:

        html_lines.append("""
            <div class="section-banner watchlist-section">
                <div class="section-banner-title">Watchlist</div>
                <div class="section-banner-subtitle">
                    Early-stage signals. Monitor for breakout velocity.
                </div>
            </div>
            """)

        for idx, t in enumerate(pdf_watchlist, 1):
            html_lines.append("<div class='trend'>")

            merch_headline = t.get("merch_headline", "")
            html_lines.append(f"<h2>{html.escape(merch_headline or f'Watchlist {idx}')}</h2>")

            source_context = t.get("source_context", "")
            if source_context:
                html_lines.append(
                    f"<p style='font-size:12px; color:#6b7280; "
                    f"font-style:italic; margin-top:-4px; margin-bottom:12px;'>"
                    f"{html.escape(source_context)}</p>"
                )

            # Extracting the trend signals for watchlist
            signals = extract_display_signals(t)

            html_lines.append("<table class='signals-table'>")
            html_lines.append("<tr>")

            for label in signals.keys():
                html_lines.append(f"<th>{label}</th>")

            html_lines.append("</tr>")
            html_lines.append("<tr>")

            for value in signals.values():
                html_lines.append(f"<td>{format_pdf_badge(value)}</td>")

            html_lines.append("</tr>")
            html_lines.append("</table>")

            html_lines.append("<p><strong>Core Insight:</strong> "
                f"{html.escape(t.get('core_insight','—'))}</p>")

            html_lines.append("<p><strong>Primary Product:</strong> "
                            f"{html.escape(t.get('primary_product','—'))}</p>")

            secondary = ", ".join(t.get("secondary_products", []))
            html_lines.append("<p><strong>Secondary Products:</strong> "
                            f"{html.escape(secondary or '—')}</p>")

            design = t.get("design_direction") or "—"

            html_lines.append(
                "<p><strong>Design Suggestion:</strong> "
                f"{html.escape(design)}</p>"
            )

            niche_variations = t.get("niche_variations") or []

            if niche_variations:
                angle_text = ", ".join(
                    nv.get("niche_name", "")
                    for nv in niche_variations[:3]
                    if nv.get("niche_name")
                )
            else:
                angle_text = "—"

            html_lines.append(
                "<p><strong>Niche Angles:</strong> "
                f"{html.escape(angle_text)}</p>"
            )

            html_lines.append("<p><strong>Risk Level:</strong> "
                            f"{html.escape(t.get('risk_level','Not specified'))}</p>")

            html_lines.append("</div>")  # end trend

        html_lines.append("</div>")  # end watchlist group

    # --------------------------
    # PDF FOOTER / ATTRIBUTION
    # --------------------------
    html_lines.append("""
    <div style="margin-top: 50px; padding-top: 20px; border-top: 1px solid #e5e5e5; text-align: center; font-family: Arial, sans-serif; font-size: 12px; color: #6b7280;">
        <p style="margin-bottom: 8px;">
            <strong>This issue was shaped by feedback from our Founding Scouts.</strong>
        </p>
        <p style="font-style: italic;">
            Forward this to a POD friend who's tired of guessing.
        </p>
    </div>
    """)

    # --------------------------
    # FINISH HTML
    # --------------------------
    html_lines.append("</body></html>")

    # Save HTML
    with open(html_path, "w", encoding="utf-8") as f:
        f.write("\n".join(html_lines))
    print(f"✅ HTML report created: {html_path}")

    # Create PDF
    import subprocess
    subprocess.run([
        "/usr/local/bin/wkhtmltopdf",
        "--enable-local-file-access",
        html_path,
        pdf_path
    ], check=True)
    print(f"📄 PDF created: {pdf_path}")
    

    # Sending Tiered Emails
    if TEST_ENV:
        print("🧪 TEST MODE — sending both emails to developer")

        send_tier1_email(
            date_str=today,
            email_body=tier1_email_body
        )

        send_tier2_email(
            date_str=today,
            email_body=tier2_email_body,
            pdf_path=pdf_path
        )

    else:
        print("📬 Sending Tier 1 emails (no attachment)…")
        tier1_emails = [c["email"] for c in tier1_contacts]
        send_tier1_email(
            to_email=tier1_emails,
            date_str=today,
            email_body=tier1_email_body
        )

        print("📬 Sending Tier 2 emails (with attachment)…")
        tier2_emails = [c["email"] for c in tier2_contacts]
        send_tier2_email(
            to_email=tier2_emails,
            date_str=today,
            email_body=tier2_email_body,
            pdf_path=pdf_path
        )

    print("📬 Tiered emails sent successfully!")

    runtime = time.time() - start_time

    log_email = build_log_email(log, runtime)

    send_email_simple(
        subject="📊 Merch Scout Run Summary",
        html_body=log_email
    )

# ---------------- ENTRY ----------------
if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        runtime = time.time() - start_time if 'start_time' in locals() else 0

        try:
            log_email = build_log_email(log if 'log' in locals() else {}, runtime)
            send_email_simple(
                subject="⚠️ Merch Scout FAILED (with logs)",
                html_body=log_email
            )
        except:
            pass

        print(f"❌ Main pipeline failed: {e}")

        if not TEST_ENV:
            send_failure_email(e)

        raise


