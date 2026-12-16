#!/usr/bin/env python3
"""Daily YouTube Google Sheets topic tracker and schema-exact replenisher.

Reads channel definitions from channels.json, checks each spreadsheet's
Pending row count, and appends non-duplicate, schema-exact topic rows when
pending rows drop below the configured threshold.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

LOGGER = logging.getLogger("sheet_replenisher")

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
GEMINI_MODELS = ("gemini-2.5-flash", "gemini-2.0-flash")
GEMINI_BATCH_SIZE = 15
RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}
STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "into",
    "when",
    "what",
    "how",
    "why",
    "who",
    "your",
    "you",
    "his",
    "her",
    "its",
    "our",
    "their",
    "are",
    "was",
    "were",
    "has",
    "had",
    "did",
    "can",
    "will",
    "all",
    "one",
    "two",
    "india",
    "indian",
    "explained",
}

WONDERTALE_SERIES = (
    "Woodland Friends",
    "Cozy Cottage Tales",
    "Magic Woods Fables",
    "Starry Night Tales",
)
WONDERTALE_CHARACTERS = (
    "fox_cub",
    "little_bear",
    "wise_owl",
    "sunny_bunny",
    "star_buddy",
)
WONDERTALE_SETTINGS = (
    "sunny_meadow",
    "starry_night",
    "cozy_cottage",
    "magic_woods",
)
LEX_CATEGORIES = (
    "Constitutional Law",
    "Criminal Law",
    "Citizen Rights",
    "Judicial System",
)
LEX_PUBLISH_DAYS = ("Wednesday", "Sunday")
AUTO_EMPTY_COLUMNS = {"YouTube_ID", "YouTube_URL", "Published_At"}


@dataclass
class ChannelRunResult:
    """Summary of processing a single channel spreadsheet."""

    channel_name: str
    handle: str
    total_rows: int
    pending_before: int
    appended_count: int
    pending_after: int
    source: str
    action: str
    error: str = ""


# ---------------------------------------------------------------------------
# Curated deterministic fallback banks (zero placeholders, non-overlapping)
# ---------------------------------------------------------------------------

WONDERTALE_FALLBACK: list[dict[str, str]] = [
    {
        "Series": "Woodland Friends",
        "Title": "Milo's Shared Apple Basket",
        "Moral": "Sharing sweet snacks turns one treat into double the smiles",
        "Characters": "fox_cub, little_bear",
        "Setting": "sunny_meadow",
        "Notes": "Milo carries a wicker apple basket up the sunny hill and splits the crispest apples with Barnaby after a long walk.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Glowing Sprout In Mossy Hollow",
        "Moral": "Gentle daily care helps tiny beginnings grow strong",
        "Characters": "sunny_bunny, wise_owl",
        "Setting": "magic_woods",
        "Notes": "Pip waters a tiny glowing sprout beside an oak root every morning while Wise Owl teaches patience.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Paper Lantern Parade",
        "Moral": "Kindness lights the way when friends walk together",
        "Characters": "star_buddy, fox_cub, little_bear",
        "Setting": "starry_night",
        "Notes": "Star Buddy helps Milo and Barnaby float warm amber lanterns along the creek path until lost crickets find home.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Checkered Picnic Blanket Rescue",
        "Moral": "Prepared helpers stay calm when unexpected gusts blow",
        "Characters": "sunny_bunny, little_bear",
        "Setting": "cozy_cottage",
        "Notes": "A sudden breeze lifts the red picnic blanket before lunch, and Barnaby anchors the corners with smooth river acorns.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "The Golden Acorn Measuring Cup",
        "Moral": "Fair sharing makes every baking project joyful",
        "Characters": "fox_cub, wise_owl",
        "Setting": "sunny_meadow",
        "Notes": "Milo uses a hollow golden acorn cup to measure oats fairly while Wise Owl bakes clover biscuits for everyone.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "Star Buddy's Lost Silver Star",
        "Moral": "Asking friends for help solves worries faster than hiding",
        "Characters": "star_buddy, sunny_bunny",
        "Setting": "starry_night",
        "Notes": "Pip spots Star Buddy's fallen silver star tangled in willow leaves and gently tosses it back with a dandelion leaf.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Tiny Wooden Acorn Boat",
        "Moral": "Testing ideas patiently helps small creations float",
        "Characters": "little_bear, fox_cub",
        "Setting": "cozy_cottage",
        "Notes": "Barnaby carves a tiny walnut-and-acorn boat in the cottage porch and learns to balance its leaf sail with Milo.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "Wise Owl's Brass Pocket Lantern",
        "Moral": "Checking carefully prevents friends from tripping in haste",
        "Characters": "wise_owl, little_bear, sunny_bunny",
        "Setting": "magic_woods",
        "Notes": "Wise Owl lifts a warm brass lantern over tangled fern roots so Barnaby and Pip cross the dusk woods safely.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "Pip's Ribbon-Tied Apple Basket",
        "Moral": "Remembering someone who is unwell shows true care",
        "Characters": "sunny_bunny, fox_cub",
        "Setting": "sunny_meadow",
        "Notes": "Pip ties a bright ribbon onto an apple basket and delivers fresh slices to Wise Owl when he rests with a sore throat.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Wishing Star Blanket Fold",
        "Moral": "Taking turns tidying up leaves more time for stargazing",
        "Characters": "little_bear, star_buddy",
        "Setting": "starry_night",
        "Notes": "Barnaby and Star Buddy fold their soft picnic blanket together before lying back to count constellations.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Sprout On The Kitchen Sill",
        "Moral": "Waiting cheerfully makes surprises even sweeter",
        "Characters": "fox_cub, sunny_bunny, wise_owl",
        "Setting": "cozy_cottage",
        "Notes": "Milo checks a terracotta cup with a glowing sprout on the sunny sill every hour until its first tiny blossom opens.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Acorn Cap Tea Party",
        "Moral": "Using imagination turns small finds into big fun",
        "Characters": "sunny_bunny, little_bear",
        "Setting": "magic_woods",
        "Notes": "Pip lines up six shiny acorn caps on a mossy stump to serve warm berry tea to Barnaby.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "The Clover Patch Picnic Map",
        "Moral": "Clear directions help everyone arrive together",
        "Characters": "wise_owl, fox_cub",
        "Setting": "sunny_meadow",
        "Notes": "Wise Owl sketches daisies and pebbles onto bark so Milo can guide the whole group to the sunlit picnic blanket.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Firefly And Lantern Chorus",
        "Moral": "Listening to quiet rhythms brings peaceful sleep",
        "Characters": "star_buddy, wise_owl",
        "Setting": "starry_night",
        "Notes": "Star Buddy dims his golden glow beside Wise Owl's porch lantern so sleepy songbirds drift gently to rest.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "Barnaby's Spilled Acorn Jar",
        "Moral": "Cleaning up a spill with a smile fixes mistakes fast",
        "Characters": "little_bear, sunny_bunny",
        "Setting": "cozy_cottage",
        "Notes": "When a jar of craft acorns tumbles across the cottage rug, Barnaby and Pip turn gathering them into a counting game.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Dewdrop On The Glowing Sprout",
        "Moral": "Noticing small wonders makes ordinary walks magical",
        "Characters": "fox_cub, star_buddy",
        "Setting": "magic_woods",
        "Notes": "Milo kneels with Star Buddy to watch morning sunlight sparkle inside a dewdrop balanced on a glowing sprout.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "The Heavy Apple Basket Relay",
        "Moral": "Heavy loads feel light when friends carry together",
        "Characters": "little_bear, fox_cub, sunny_bunny",
        "Setting": "sunny_meadow",
        "Notes": "Milo, Pip, and Barnaby pass a big orchard apple basket hand-to-hand up the meadow trail without dropping one apple.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Midnight Lantern Window Signal",
        "Moral": "Keeping a friendly light on welcomes travelers home",
        "Characters": "wise_owl, fox_cub",
        "Setting": "starry_night",
        "Notes": "Wise Owl hangs a warm honey-colored lantern in the branch window so Milo finds his way back from the ridge.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Polka-Dot Picnic Basket Cushion",
        "Moral": "Sharing the coziest spot shows thoughtful manners",
        "Characters": "sunny_bunny, star_buddy",
        "Setting": "cozy_cottage",
        "Notes": "Pip offers the softest patchwork corner of the picnic blanket to Star Buddy during rainy-day indoor storytelling.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Whispering Acorn Whistle",
        "Moral": "Soft signals work better than loud shouting in the woods",
        "Characters": "fox_cub, wise_owl",
        "Setting": "magic_woods",
        "Notes": "Wise Owl shows Milo how a hollow acorn cap makes a gentle flute call that gathers friends without startling birds.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "The Sprout Under The Straw Hat",
        "Moral": "Protecting fragile things shows gentle strength",
        "Characters": "little_bear, sunny_bunny",
        "Setting": "sunny_meadow",
        "Notes": "Barnaby shades a tender glowing sprout under his woven straw hat during noon sun while Pip fetches cool brook water.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Shooting Star Counting Game",
        "Moral": "Cheering for someone else's turn spreads joy",
        "Characters": "star_buddy, fox_cub, sunny_bunny",
        "Setting": "starry_night",
        "Notes": "Lying on a wide starry picnic blanket, Star Buddy celebrates every bright streak Milo and Pip spot across the sky.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Warm Cinnamon Apple Pie",
        "Moral": "Following recipe steps carefully prevents kitchen surprises",
        "Characters": "little_bear, wise_owl",
        "Setting": "cozy_cottage",
        "Notes": "Barnaby counts every slice from the apple basket carefully with Wise Owl until a golden pie fills the cottage with warmth.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Lantern Bridge Of Stepping Logs",
        "Moral": "Steady teamwork helps shy friends cross tricky paths",
        "Characters": "sunny_bunny, fox_cub, little_bear",
        "Setting": "magic_woods",
        "Notes": "Holding small glowing lanterns, Milo and Barnaby light each mossy log while Pip hops calmly across the stream.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "The Sunlit Blanket Book Swap",
        "Moral": "Swapping favorite stories multiplies everyone's adventures",
        "Characters": "wise_owl, sunny_bunny",
        "Setting": "sunny_meadow",
        "Notes": "Wise Owl spreads a patchwork picnic blanket under the clover tree so friends can trade picture books after play.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Acorn Rattle Lullaby",
        "Moral": "Soft music helps nervous hearts feel safe at night",
        "Characters": "little_bear, star_buddy",
        "Setting": "starry_night",
        "Notes": "Barnaby shakes a dry acorn rattle softly while Star Buddy hums a bedtime tune beside the bedroom lantern.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Sprout Jar Labeling Day",
        "Moral": "Neat labels help friends care for shared projects",
        "Characters": "fox_cub, wise_owl",
        "Setting": "cozy_cottage",
        "Notes": "Milo draws tiny leaf tags for each glowing sprout cup on the cottage shelf so everyone remembers which one needs water.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Starlight Dew Apple Orchard",
        "Moral": "Saying thank you honors the hard work of others",
        "Characters": "star_buddy, little_bear",
        "Setting": "magic_woods",
        "Notes": "Barnaby leaves a painted thank-you pebble beside the magic orchard tree after filling his apple basket.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "Pip's Balanced Acorn Tower",
        "Moral": "Starting with a wide base keeps big goals steady",
        "Characters": "sunny_bunny, wise_owl",
        "Setting": "sunny_meadow",
        "Notes": "After two tumbles, Wise Owl shows Pip how placing the largest acorns at the bottom keeps the picnic tower standing.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Twilight Lantern Boat Drift",
        "Moral": "Letting go of little worries brings peaceful dreams",
        "Characters": "fox_cub, star_buddy",
        "Setting": "starry_night",
        "Notes": "Milo places a tiny leaf lantern beside a bright falling-star reflection on the quiet pond before bedtime.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Extra Mug On The Picnic Blanket",
        "Moral": "Always making room for one more friend builds community",
        "Characters": "little_bear, fox_cub, wise_owl",
        "Setting": "cozy_cottage",
        "Notes": "Barnaby sets an extra wooden mug on the porch picnic blanket just in time for Wise Owl's surprise afternoon visit.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Sprout That Shared Its Shade",
        "Moral": "Growing strong lets us shelter smaller neighbors",
        "Characters": "wise_owl, star_buddy",
        "Setting": "magic_woods",
        "Notes": "Wise Owl shows Star Buddy how last spring's glowing sprout now shields tiny ladybugs under broad emerald leaves.",
    },
    {
        "Series": "Woodland Friends",
        "Title": "The Crisp Morning Apple Count",
        "Moral": "Checking carefully ensures nobody gets left out",
        "Characters": "fox_cub, sunny_bunny, star_buddy",
        "Setting": "sunny_meadow",
        "Notes": "Milo counts five shiny apples in the basket so every meadow friend receives an equal crisp slice.",
    },
    {
        "Series": "Starry Night Tales",
        "Title": "The Lantern Keeper's Promise",
        "Moral": "Keeping small promises earns big trust",
        "Characters": "wise_owl, little_bear",
        "Setting": "starry_night",
        "Notes": "Wise Owl returns Barnaby's borrowed brass lantern polished bright before dusk just as he promised.",
    },
    {
        "Series": "Cozy Cottage Tales",
        "Title": "The Rainy Day Acorn Mosaic",
        "Moral": "Patience turns scattered pieces into something lovely",
        "Characters": "sunny_bunny, fox_cub",
        "Setting": "cozy_cottage",
        "Notes": "Pip and Milo arrange colored leaves and smooth acorns on the cottage rug into a bright smiling sun.",
    },
    {
        "Series": "Magic Woods Fables",
        "Title": "The Starry Picnic Under Silver Oaks",
        "Moral": "Gratitude turns simple meals into treasured feasts",
        "Characters": "star_buddy, little_bear, sunny_bunny",
        "Setting": "magic_woods",
        "Notes": "Under glowing lanterns and silver oak leaves, Star Buddy, Barnaby, and Pip thank each other for a joyful day.",
    },
]

LEX_INDIA_FALLBACK: list[dict[str, str]] = [
    {
        "Topic / Subject": "Article 356 & Federalism: How Centre-State Powers Work",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Indian Federalism Explained: Article 356, Governor Powers & S.R. Bommai",
        "Core Sections / Articles Covered": "Articles 245-256, Article 356, Seventh Schedule, S.R. Bommai v. Union of India (1994)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can the Central Government dismiss an elected Chief Minister anytime? 1. Union, State & Concurrent Lists 2. Role of the Governor under Article 163 3. Misuse of President's Rule before 1994 4. S.R. Bommai 9-judge guardrails 5. Modern Governor-CM clashes",
        "Thumbnail Text Idea": "CAN CENTRE DISMISS A CM?",
        "Related Short to Link": "S.R. Bommai (1994)",
    },
    {
        "Topic / Subject": "Zero-Cost Legal Aid: How NALSA & Free Lawyers Work",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "How to Get a FREE Lawyer in India (Article 39A & NALSA Guide)",
        "Core Sections / Articles Covered": "Article 39A, Article 21, Legal Services Authorities Act 1987, Hussainara Khatoon (1979)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Cannot afford a ₹50,000 lawyer? The Constitution guarantees you one free. 1. Origin in Article 39A & Hussainara Khatoon 2. Who qualifies automatically (Women, Children, SC/ST, Low Income) 3. NALSA, SLSA & DLSA structure 4. Step-by-step online application 5. Lok Adalat fast settlements",
        "Thumbnail Text Idea": "FREE GOVT LAWYER GUIDE",
        "Related Short to Link": "Hussainara Khatoon (1979)",
    },
    {
        "Topic / Subject": "Right Against Self-Incrimination & Narco-Test Laws",
        "Category": "Criminal Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Can Police Force a Lie Detector or Phone Unlock? Article 20(3) Explained",
        "Core Sections / Articles Covered": "Article 20(3), BNSS Section 180, Selvi v. State of Karnataka (2010), Kathi Kalu Oghad (1961)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can police force you to confess or undergo a narco-analysis test? 1. Meaning of Article 20(3) protection 2. Selvi verdict banning forced narco/polygraph tests 3. Confessions to police vs Magistrate (BSA Sec. 23) 4. Fingerprints vs testimonial evidence 5. Phone password legal debate",
        "Thumbnail Text Idea": "CAN POLICE FORCE CONFESSION?",
        "Related Short to Link": "Selvi v. State of Karnataka (2010)",
    },
    {
        "Topic / Subject": "Uniform Rights of Tenants & Rent Agreement Laws in India",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Tenant Rights in India Every Renter Must Know | Model Tenancy Act",
        "Core Sections / Articles Covered": "Transfer of Property Act Sec. 105-111, Model Tenancy Act 2021, State Rent Control Acts",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can your landlord cut electricity or throw you out without notice? 1. Essential services protection (water & power) 2. Security deposit caps & refund rules 3. Registered vs 11-month notarized agreements 4. Valid eviction grounds & Rent Authority 5. Legal steps against illegal lockouts",
        "Thumbnail Text Idea": "LANDLORD ILLEGAL EVICTION?",
        "Related Short to Link": "Citizen Rights Essentials",
    },
    {
        "Topic / Subject": "Contempt of Court: Civil vs Criminal Contempt Explained",
        "Category": "Judicial System",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Contempt of Court in India Explained | Criticism vs Scandalizing Judiciary",
        "Core Sections / Articles Covered": "Articles 129 & 215, Contempt of Courts Act 1971 Sec. 2(b) & 2(c), Article 19(1)(a)",
        "Video Hook & 5-Step Chapter Outline": "Hook: When does criticizing a judge become a punishable crime? 1. Constitutional powers of SC & High Courts 2. Civil vs Criminal Contempt difference 3. Fair criticism defence under Sec. 5 4. Truth as a valid defence (2006 Amendment) 5. Landmark Supreme Court contempt cases",
        "Thumbnail Text Idea": "CRITICIZING JUDGES = JAIL?",
        "Related Short to Link": "Shreya Singhal (2015)",
    },
    {
        "Topic / Subject": "Plea Bargaining & Compoundable Offences Under BNSS",
        "Category": "Criminal Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Plea Bargaining in India Explained (BNSS Sections 289-300)",
        "Core Sections / Articles Covered": "BNSS Sections 289-300, BNSS Section 359 (Compounding of Offences)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can an accused settle a criminal case early for a lighter sentence? 1. Why India introduced plea bargaining 2. Which offences qualify (up to 7 years, non-socioeconomic) 3. Step-by-step court application & mutually satisfactory disposition 4. Plea bargaining vs compounding 5. Impact on case pendency",
        "Thumbnail Text Idea": "SETTLE CRIMINAL CASE EARLY?",
        "Related Short to Link": "IPC to BNS Changes",
    },
    {
        "Topic / Subject": "Anti-Defection Law (Tenth Schedule): Speaker Powers & Loopholes",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Anti-Defection Law Explained | Tenth Schedule, Whip & Speaker Role",
        "Core Sections / Articles Covered": "Tenth Schedule, 52nd & 91st Amendments, Kihoto Hollohan (1992), Keisham Meghachandra (2020)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why do MLAs switch parties overnight—and when do they lose their seat? 1. 1985 52nd Amendment origin 2. Disqualification triggers (Whip violation & voluntary resignation) 3. The 2/3rds Merger exception 4. Kihoto Hollohan judicial review over Speaker 5. Recent Maharashtra & 3-month rule",
        "Thumbnail Text Idea": "HOW MLAs SWITCH PARTIES",
        "Related Short to Link": "Kihoto Hollohan (1992)",
    },
    {
        "Topic / Subject": "Right to Education (Article 21A) & 25% EWS School Quota",
        "Category": "Citizen Rights",
        "Target Duration": "6-7 min",
        "SEO YouTube Title": "Article 21A & RTE Act 2009 Explained | 25% Free Private School Seat Rule",
        "Core Sections / Articles Covered": "Article 21A, 86th Amendment 2002, RTE Act 2009 Sec. 12(1)(c), Society for Unaided Schools (2012)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Private schools must reserve 25% seats free—how does RTE actually work? 1. Unni Krishnan judgment to 86th Amendment 2. Who qualifies under EWS & Disadvantaged Groups 3. No-detention & anti-capitation fee bans 4. Supreme Court upholding Sec. 12(1)(c) 5. How parents apply & file complaints",
        "Thumbnail Text Idea": "25% FREE PRIVATE SCHOOL SEAT",
        "Related Short to Link": "Fundamental Rights Overview",
    },
    {
        "Topic / Subject": "Doctrine of Eclipse, Severability & Waiver Under Article 13",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Article 13 Doctrines Explained for CLAT & UPSC | Eclipse, Severability, Waiver",
        "Core Sections / Articles Covered": "Article 13(1)-(4), Bhikaji Narain (1955), R.M.D.C. (1957), Basheshar Nath (1959)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why does an unconstitutional pre-1950 law sleep instead of dying? 1. Meaning of 'Law' & Judicial Review in Art. 13 2. Doctrine of Eclipse (Bhikaji Narain) 3. Doctrine of Severability (R.M.D.C.) 4. Why citizens cannot waive Fundamental Rights (Basheshar Nath) 5. Exam comparison table",
        "Thumbnail Text Idea": "ARTICLE 13: 3 KEY DOCTRINES",
        "Related Short to Link": "Kesavananda Bharati (1973)",
    },
    {
        "Topic / Subject": "Double Jeopardy & Ex-Post Facto Laws (Article 20)",
        "Category": "Constitutional Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Article 20 Explained: Can You Be Punished Twice for One Crime?",
        "Core Sections / Articles Covered": "Article 20(1), Article 20(2), BNSS Section 337, Maqbool Hussain (1953), Kedar Nath (1953)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can Parliament make an act illegal yesterday and jail you today? 1. Ex-post facto protection (criminal vs civil/tax laws) 2. Beneficial retroactive sentencing rule 3. Double Jeopardy under Art. 20(2) vs BNSS Sec. 337 4. Departmental inquiry vs court trial 5. UPSC/CLAT quick quiz",
        "Thumbnail Text Idea": "PUNISHED TWICE FOR 1 CRIME?",
        "Related Short to Link": "Maneka Gandhi (1978)",
    },
    {
        "Topic / Subject": "Traffic Police Stops & Motor Vehicles Act Citizen Rights",
        "Category": "Citizen Rights",
        "Target Duration": "6-7 min",
        "SEO YouTube Title": "Traffic Police Legal Rights in India | DigiLocker, Challan & Vehicle Seizure",
        "Core Sections / Articles Covered": "Motor Vehicles Act 1988 Sec. 130, 158, 207, Central Motor Vehicles Rules Rule 139, IT Act Sec. 10A",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can a constable snatch your bike keys or reject DigiLocker RC? 1. Legal validity of DigiLocker & mParivahan documents 2. Who can stop & seize vehicles (rank rules) 3. Snatching keys vs issuing e-challan 4. Breathalyzer & medical test rights 5. How to contest wrong challans in Virtual Court",
        "Thumbnail Text Idea": "TRAFFIC POLICE RULES YOU NEED",
        "Related Short to Link": "Police Arrest Safeguards",
    },
    {
        "Topic / Subject": "Bharatiya Sakshya Adhiniyam (BSA): Electronic & WhatsApp Evidence",
        "Category": "Criminal Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "WhatsApp Chats & CCTV as Court Evidence Under BSA 2023 (Section 63)",
        "Core Sections / Articles Covered": "BSA 2023 Sections 57, 61, 63, Arjun Panditrao Khotkar (2020), Anvar P.V. (2014)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Is a forwarded screenshot enough to win or lose a court case? 1. Shift from Evidence Act Sec. 65B to BSA Sec. 63 2. Electronic records as primary vs secondary evidence 3. Hash value & dual certificate requirement 4. WhatsApp chats, emails & CCTV admissibility 5. Common pitfalls in trials",
        "Thumbnail Text Idea": "WHATSAPP CHATS IN COURT?",
        "Related Short to Link": "IPC to BNS & BSA",
    },
    {
        "Topic / Subject": "Lok Adalats, Mediation Act 2023 & Fast Alternative Justice",
        "Category": "Judicial System",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Lok Adalat & Mediation Act 2023 Explained | Settle Disputes Without Court Delay",
        "Core Sections / Articles Covered": "Legal Services Authorities Act 1987 Sec. 19-22E, Mediation Act 2023, CPC Section 89",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why fight a 10-year lawsuit when a 1-day award is final and fee-free? 1. How Lok Adalat differs from regular courts 2. No court fee & binding award with no appeal 3. Permanent Lok Adalat for public utilities 4. Mediation Act 2023 timelines & enforceability 5. Which disputes cannot be settled",
        "Thumbnail Text Idea": "NO COURT FEE, FINAL ORDER",
        "Related Short to Link": "PIL & Access to Justice",
    },
    {
        "Topic / Subject": "Preventive Detention Laws in India (Article 22(4)-(7) & NSA)",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Preventive Detention in India Explained | Article 22 Safeguards vs NSA",
        "Core Sections / Articles Covered": "Article 22(4)-(7), 44th Amendment, National Security Act 1980, A.K. Roy v. Union of India (1982)",
        "Video Hook & 5-Step Chapter Outline": "Hook: How can the state jail someone without a crime or trial for 3 months? 1. Punitive vs Preventive Detention difference 2. Advisory Board 3-month shield 3. Right to representation & grounds of detention 4. Public order vs law and order distinction 5. Supreme Court strict scrutiny rules",
        "Thumbnail Text Idea": "JAILED WITHOUT A TRIAL?",
        "Related Short to Link": "ADM Jabalpur (1976)",
    },
    {
        "Topic / Subject": "Cheque Bounce Law (Section 138 NI Act): Timeline & Punishment",
        "Category": "Criminal Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Cheque Bounce Case in India (Section 138 NI Act) | Notice, Timeline & Jail",
        "Core Sections / Articles Covered": "Negotiable Instruments Act 1881 Sec. 138, 142, 143A, 148, Dashrath Rupsingh Rathod",
        "Video Hook & 5-Step Chapter Outline": "Hook: Miss one 30-day notice deadline and your cheque bounce case collapses! 1. Valid cheque bounce conditions (legally enforceable debt) 2. Strict 3-month, 30-day & 15-day statutory clock 3. Interim 20% compensation under Sec. 143A 4. Jurisdiction rules & summary trial 5. Defences & compounding",
        "Thumbnail Text Idea": "CHEQUE BOUNCE: 30-DAY RULE",
        "Related Short to Link": "Citizen Rights Essentials",
    },
    {
        "Topic / Subject": "Freedom of Religion & Secularism (Articles 25 to 28)",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Articles 25-28 Explained | Indian Secularism, Essential Practices & SC Tests",
        "Core Sections / Articles Covered": "Articles 25-28, Preamble (42nd Amendment), Shirur Mutt (1954), Sabarimala Review (2019)",
        "Video Hook & 5-Step Chapter Outline": "Hook: How does India's positive secularism differ from France or the USA? 1. Conscience & profession rights under Art. 25 2. Public order, morality & health limits 3. Essential Religious Practices doctrine 4. Denomination autonomy (Art. 26) & taxes (Art. 27) 5. Religious instruction in schools (Art. 28)",
        "Thumbnail Text Idea": "INDIAN SECULARISM DECODED",
        "Related Short to Link": "Shah Bano (1985)",
    },
    {
        "Topic / Subject": "Judicial Review vs Judicial Activism vs Judicial Overreach",
        "Category": "Judicial System",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Judicial Review vs Activism vs Overreach in India | Separation of Powers",
        "Core Sections / Articles Covered": "Articles 13, 32, 136, 142, 226, Minerva Mills (1980), L. Chandra Kumar (1997)",
        "Video Hook & 5-Step Chapter Outline": "Hook: When does protecting the Constitution cross into running the government? 1. Judicial Review as Basic Structure 2. Rise of Judicial Activism via PILs 3. Article 142 'Complete Justice' powers 4. Examples flagged as Overreach 5. Maintaining Separation of Powers balance",
        "Thumbnail Text Idea": "COURTS vs PARLIAMENT LINE",
        "Related Short to Link": "Kesavananda Bharati (1973)",
    },
    {
        "Topic / Subject": "How to Draft & Register a Valid Will in India",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "How to Make a Valid Will in India (Step-by-Step) | Indian Succession Act",
        "Core Sections / Articles Covered": "Indian Succession Act 1925 Sec. 59-63, Registration Act 1908 Sec. 18",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why do family property disputes last 20 years after a poorly written Will? 1. Who can make a Will & self-acquired vs ancestral property 2. Two-witness attestation rule (Sec. 63) 3. Registration vs Probate explained 4. Common mistakes that invalidate Wills 5. Safe storage & executor role",
        "Thumbnail Text Idea": "MAKE A FOOLPROOF WILL",
        "Related Short to Link": "Property & Citizen Law",
    },
    {
        "Topic / Subject": "BNS Section 103-106: Murder vs Culpable Homicide Explained",
        "Category": "Criminal Law",
        "Target Duration": "8-10 min",
        "SEO YouTube Title": "Murder vs Culpable Homicide Under BNS 2023 | Classic Law School Distinction",
        "Core Sections / Articles Covered": "BNS Sections 100, 101, 103, 105, 106, Virsa Singh v. State of Punjab (1958)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Two people kill someone—why does one get life/death and the other 10 years? 1. Culpable Homicide genus vs Murder species 2. 4 limbs of BNS Sec. 101 (Intention & Knowledge) 3. 5 Exceptions reducing Murder to Culpable Homicide 4. Virsa Singh test explained simply 5. Hit-and-run & negligence (Sec. 106)",
        "Thumbnail Text Idea": "MURDER vs HOMICIDE (BNS)",
        "Related Short to Link": "IPC to BNS Changes",
    },
    {
        "Topic / Subject": "Money Bills vs Ordinary Bills: Article 110 & Speaker's Certification",
        "Category": "Constitutional Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Money Bill vs Financial Bill in India (Article 110) | Rajya Sabha Powers",
        "Core Sections / Articles Covered": "Articles 107-110, 117, K.S. Puttaswamy Aadhaar Judgment (2018), Rojer Mathew (2019)",
        "Video Hook & 5-Step Chapter Outline": "Hook: How can a Money Bill bypass the Rajya Sabha in just 14 days? 1. Strict 7 criteria of Article 110(1) 2. Ordinary vs Money vs Financial Bills I & II 3. Why Speaker's decision was questioned in Aadhaar case 4. 7-Judge Constitution Bench reference 5. UPSC Prelims elimination tricks",
        "Thumbnail Text Idea": "MONEY BILL LOOPHOLE?",
        "Related Short to Link": "Justice K.S. Puttaswamy (2017)",
    },
    {
        "Topic / Subject": "Medical Negligence & Patient Rights in India",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Medical Negligence Laws in India | Patient Rights & Supreme Court Rules",
        "Core Sections / Articles Covered": "Consumer Protection Act 2019, BNS Section 106(1), Jacob Mathew v. State of Punjab (2005)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can a hospital hold a body over unpaid bills or avoid liability for botched care? 1. Civil vs Criminal medical negligence 2. Bolam Test & Jacob Mathew safeguards for doctors 3. Patient Rights Charter (Emergency care, records, second opinion) 4. Filing in Consumer Commission 5. Real compensation payouts",
        "Thumbnail Text Idea": "HOSPITAL NEGLIGENCE RIGHTS",
        "Related Short to Link": "Article 21 Right to Life",
    },
    {
        "Topic / Subject": "Right to Constitutional Remedies & Public Authorities Under Art. 12",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "What Counts as 'State' Under Article 12? | R.D. Shetty to Zee Telefilms",
        "Core Sections / Articles Covered": "Article 12, Article 226, Ajay Hasia (1981), Pradeep Kumar Biswas (2002), Zee Telefilms (2005)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why can you file a writ against ONGC or a university, but not BCCI under Art. 12? 1. Four categories inside Article 12 2. Meaning of 'Other Authorities' evolution 3. Ajay Hasia 6-factor instrumentality test 4. BCCI under Art. 226 vs Art. 12 5. Can Judiciary itself be 'State'?",
        "Thumbnail Text Idea": "WHO IS 'STATE' IN ART. 12?",
        "Related Short to Link": "5 Types of Writs",
    },
    {
        "Topic / Subject": "Private Defence in Indian Criminal Law (BNS Sections 34-44)",
        "Category": "Criminal Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Self-Defence Laws in India (BNS Sections 34-44) | When Is Force Legal?",
        "Core Sections / Articles Covered": "BNS Sections 34-44, Darshan Singh v. State of Punjab (2010)",
        "Video Hook & 5-Step Chapter Outline": "Hook: If an attacker breaks into your home, how far can self-defence legally go? 1. Core rule: no duty to retreat cowardly 2. When private defence of body extends to death (Sec. 38) 3. When property defence extends to death (Sec. 41) 4. Strict limits against public servants & excess force 5. Landmark acquittals",
        "Thumbnail Text Idea": "SELF-DEFENCE LEGAL LIMITS",
        "Related Short to Link": "IPC to BNS Changes",
    },
    {
        "Topic / Subject": "Special Leave Petition (Article 136): Supreme Court's Discretionary Sword",
        "Category": "Judicial System",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Article 136 SLP Explained | How Cases Jump Straight to Supreme Court",
        "Core Sections / Articles Covered": "Article 136, Article 132-134, Pritam Singh v. State (1950), Kunhayammed (2000)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why does the Supreme Court dismiss 85% of SLPs in two minutes? 1. Statutory appeals vs Article 136 discretion 2. Which tribunals & courts fall under Art. 136 (excluding military tribunals) 3. Civil vs Criminal SLP criteria 4. Doctrine of Merger (Kunhayammed) 5. Curative & Review Petitions",
        "Thumbnail Text Idea": "ARTICLE 136 SLP DECODED",
        "Related Short to Link": "Collegium & Judiciary",
    },
    {
        "Topic / Subject": "Directive Principles (DPSP) vs Fundamental Rights Conflict",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Fundamental Rights vs DPSP (Part III vs Part IV) | Complete SC Timeline",
        "Core Sections / Articles Covered": "Articles 31C, 36-51, Champakam Dorairajan (1951), Minerva Mills (1980)",
        "Video Hook & 5-Step Chapter Outline": "Hook: What wins when a citizen's right clashes with a government welfare goal? 1. Enforceable Part III vs non-justiciable Part IV 2. Champakam Dorairajan supremacy ruling 3. 25th & 42nd Amendments battle over Art. 31C 4. Minerva Mills 'Golden Balance' rule 5. DPSPs elevated into Art. 21 rights",
        "Thumbnail Text Idea": "FR vs DPSP: WHO WINS?",
        "Related Short to Link": "Kesavananda Bharati (1973)",
    },
    {
        "Topic / Subject": "Maintenance & Domestic Violence Protection Laws in India",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Maintenance & Domestic Violence Act 2005 Explained | Rajnesh v. Neha",
        "Core Sections / Articles Covered": "BNSS Section 144, PWDVA 2005 Sections 12-23, Rajnesh v. Neha (2020)",
        "Video Hook & 5-Step Chapter Outline": "Hook: How do Indian courts calculate fair maintenance without hidden income tricks? 1. Sec. 144 BNSS secular maintenance right 2. Shared household & protection orders under PWDVA 2005 3. Rajnesh v. Neha mandatory Asset-Liability affidavit 4. Overlapping maintenance adjustment rule 5. Enforcement & arrears",
        "Thumbnail Text Idea": "MAINTENANCE & PWDVA RULES",
        "Related Short to Link": "Shah Bano (1985)",
    },
    {
        "Topic / Subject": "Sedition Replaced: BNS Section 152 vs Old IPC Section 124A",
        "Category": "Criminal Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Did BNS Really Abolish Sedition? Section 152 BNS vs IPC 124A Explained",
        "Core Sections / Articles Covered": "BNS Section 152, Old IPC Section 124A, Kedar Nath Singh (1962), S.G. Vombatkere (2022)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Everyone heard sedition was repealed—so what is Section 152 of BNS? 1. Colonial origins of IPC 124A 2. Kedar Nath 'incitement to violence' test 3. Supreme Court 2022 abeyance order 4. Text of BNS Sec. 152 (sovereignty & integrity) 5. Lawful protest vs punishable offence",
        "Thumbnail Text Idea": "SEDITION GONE OR RENAMED?",
        "Related Short to Link": "Free Speech Restrictions",
    },
    {
        "Topic / Subject": "Parliamentary Privileges & Immunity of MPs/MLAs (Article 105)",
        "Category": "Constitutional Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Article 105 & Sita Soren (2024) | Are MPs Immune From Bribery Charges?",
        "Core Sections / Articles Covered": "Articles 105 & 194, Sita Soren v. Union of India (2024), P.V. Narasimha Rao (1998)",
        "Video Hook & 5-Step Chapter Outline": "Hook: For 26 years, lawmakers could escape bribery charges for votes—until 2024. 1. Purpose of legislative free speech immunity 2. Individual vs collective privileges 3. The controversial 1998 Narasimha Rao loophole 4. 7-Judge Sita Soren unanimous reversal 5. Contempt of House vs Fundamental Rights",
        "Thumbnail Text Idea": "MP IMMUNITY ENDED (2024)",
        "Related Short to Link": "Constitutional Landmarks",
    },
    {
        "Topic / Subject": "Tribunals in India (Articles 323A & 323B): Fast Courts or Bottlenecks?",
        "Category": "Judicial System",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "CAT, NCLT, NGT & Tribunals Explained | Articles 323A, 323B & L. Chandra Kumar",
        "Core Sections / Articles Covered": "Articles 323A & 323B, 42nd Amendment, L. Chandra Kumar (1997), Madras Bar Association (2021)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why do tax, company & environmental cases skip District Courts? 1. Difference between Art. 323A & 323B 2. CAT, NCLT, NGT & Armed Forces Tribunal roles 3. Why SC restored High Court review in L. Chandra Kumar 4. Tribunal independence & member tenure battles 5. Pendency realities",
        "Thumbnail Text Idea": "HOW TRIBUNALS ACTUALLY WORK",
        "Related Short to Link": "Collegium & Judiciary",
    },
    {
        "Topic / Subject": "Zero-Tolerance Bail & Preventive Arrest: Arnesh Kumar & Satender Antil Rules",
        "Category": "Criminal Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Notice Before Arrest Rule (BNSS Sec. 35) | Arnesh Kumar Checklist",
        "Core Sections / Articles Covered": "BNSS Section 35(3), Arnesh Kumar v. State of Bihar (2014), Satender Kumar Antil (2022)",
        "Video Hook & 5-Step Chapter Outline": "Hook: For offences under 7 years, police CANNOT arrest you without written checklist reasons! 1. Why mechanical arrests flooded Indian jails 2. Mandatory Sec. 35(3) notice rule 3. 5-point Magistrate remand scrutiny 4. Satender Kumar Antil A-B-C-D bail categories 5. Contempt action against erring officers",
        "Thumbnail Text Idea": "NO ARREST UNDER 7 YEARS?",
        "Related Short to Link": "Police Arrest Safeguards",
    },
    {
        "Topic / Subject": "Citizenship Law in India (Articles 5-11 & Citizenship Act 1955)",
        "Category": "Constitutional Law",
        "Target Duration": "8-9 min",
        "SEO YouTube Title": "Indian Citizenship Explained | Articles 5-11, 5 Ways to Acquire & OCI Rules",
        "Core Sections / Articles Covered": "Articles 5-11, Citizenship Act 1955 Sec. 3-10, Section 6A Assam Accord (2024)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Being born in India doesn't automatically grant citizenship anymore—here is why. 1. Partition rules in Articles 5-11 2. Five legal routes (Birth, Descent, Registration, Naturalisation, Territory) 3. How Indian citizenship is lost (Single Citizenship rule) 4. OCI vs NRI vs PIO clarity 5. SC 2024 Sec. 6A ruling",
        "Thumbnail Text Idea": "INDIAN CITIZENSHIP RULES",
        "Related Short to Link": "Fundamental Rights Overview",
    },
    {
        "Topic / Subject": "Gig Worker & Private Employee Rights in India (Labour Codes)",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Employee & Gig Worker Legal Rights in India | Notice Period, PF & Gratuity",
        "Core Sections / Articles Covered": "Payment of Wages Act, Payment of Gratuity Act 1972, EPF Act, Code on Social Security 2020",
        "Video Hook & 5-Step Chapter Outline": "Hook: Can your company withhold salary or enforce an abusive bond if you resign? 1. Legal validity of employment bonds (Sec. 27 Contract Act) 2. Notice period vs buyout & F&F timelines 3. Mandatory PF & 5-year (or 4y 240d) Gratuity rule 4. Gig & platform worker recognition 5. Labour Commissioner remedies",
        "Thumbnail Text Idea": "BOSS HOLDING SALARY? LAW SAYS",
        "Related Short to Link": "POSH Act 2013",
    },
    {
        "Topic / Subject": "How a Bill Becomes Law & Presidential Veto Powers (Articles 107-111)",
        "Category": "Constitutional Law",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "How Laws Are Passed in India | 3 Readings, Joint Sitting & Pocket Veto",
        "Core Sections / Articles Covered": "Articles 107, 108, 111, 123, D.C. Wadhwa v. State of Bihar (1987)",
        "Video Hook & 5-Step Chapter Outline": "Hook: How can an Indian President quietly stall a law forever without rejecting it? 1. Public vs Private Member Bills 2. Three Readings & Parliamentary Committees 3. Joint Sitting deadlock resolution (Art. 108) 4. Absolute, Suspensive & Pocket Vetoes (Art. 111) 5. Ordinance misuse & D.C. Wadhwa limit",
        "Thumbnail Text Idea": "PRESIDENT'S POCKET VETO",
        "Related Short to Link": "Basic Structure Doctrine",
    },
    {
        "Topic / Subject": "High Court Writs vs Supreme Court Writs: Practical Choice Guide",
        "Category": "Judicial System",
        "Target Duration": "6-7 min",
        "SEO YouTube Title": "Article 32 vs Article 226: Which Court Should You Approach First?",
        "Core Sections / Articles Covered": "Article 32, Article 226, Romesh Thappar (1950), Kanubhai Brahmbhatt (1987)",
        "Video Hook & 5-Step Chapter Outline": "Hook: Why did the Supreme Court tell petitioners to go to the High Court first? 1. Narrow vs Wide scope (FR only vs FR + Legal Rights) 2. Territorial jurisdiction rule (cause of action) 3. Why SC itself cannot refuse Art. 32 lightly 4. Exhaustion of alternative remedy rule 5. Practical litigation timeline",
        "Thumbnail Text Idea": "HIGH COURT OR SUPREME COURT?",
        "Related Short to Link": "5 Types of Writs",
    },
    {
        "Topic / Subject": "Environmental Constitutionalism: Right to Clean Air & Green Tribunals",
        "Category": "Citizen Rights",
        "Target Duration": "7-8 min",
        "SEO YouTube Title": "Right to Clean Environment in India | M.C. Mehta, NGT & Climate Right (2024)",
        "Core Sections / Articles Covered": "Articles 21, 48A, 51A(g), NGT Act 2010, M.C. Mehta Cases, M.K. Ranjitsinh (2024)",
        "Video Hook & 5-Step Chapter Outline": "Hook: In 2024, the Supreme Court recognized a Fundamental Right against climate change! 1. Constitutional duties under Art. 48A & 51A(g) 2. Polluter Pays & Precautionary Principles 3. M.C. Mehta landmark clean-up cases 4. Filing complaints in NGT 5. 2024 Right Against Climate Change verdict",
        "Thumbnail Text Idea": "NEW CLIMATE RIGHT IN INDIA",
        "Related Short to Link": "Article 21 Right to Life",
    },
    {
        "Topic / Subject": "Criminal Trial Stages in India: From FIR to Judgment Under BNSS",
        "Category": "Criminal Law",
        "Target Duration": "8-10 min",
        "SEO YouTube Title": "How a Criminal Case Moves in Indian Courts | Complete BNSS Flowchart",
        "Core Sections / Articles Covered": "BNSS Sections 173, 193, 250-265, 351, 392",
        "Video Hook & 5-Step Chapter Outline": "Hook: What actually happens inside a criminal court between an FIR and final verdict? 1. Investigation & Chargesheet (60/90 days) 2. Cognizance, Summons & Framing of Charges 3. Prosecution Evidence & Chief/Cross Examination 4. Accused statement (Sec. 351) & Defence 5. Arguments, Judgment & Appeal",
        "Thumbnail Text Idea": "FIR TO VERDICT: FULL FLOW",
        "Related Short to Link": "FIR vs Zero FIR vs e-FIR",
    },
]

EARTH616_FALLBACK_ARCS: list[dict[str, Any]] = [
    {
        "Series Name": "The Galactus Trilogy (1966)",
        "Category": "Cosmic Saga",
        "Year": "1966",
        "Parts": [
            (
                "Why The Watcher Panicked When Silver Surfer Entered Earth's Orbit",
                "Uatu breaks his non-interference vow to hide Earth as Silver Surfer arrives ahead of his master.",
                "Silver Surfer, Uatu the Watcher, Fantastic Four",
            ),
            (
                "The First Appearance of Galactus — World Devourer",
                "Galactus descends onto the Baxter Building roof and builds an elemental converter to drain Earth's energy.",
                "Galactus, Silver Surfer, Reed Richards, Sue Storm",
            ),
            (
                "How Alicia Masters Awakened Silver Surfer's Forgotten Soul",
                "Blind sculptor Alicia Masters reminds Norrin Radd of nobility, turning the herald against Galactus.",
                "Silver Surfer, Alicia Masters, Galactus, Thing",
            ),
            (
                "The Ultimate Nullifier — The Gun That Terrified Galactus",
                "Human Torch steals the Ultimate Nullifier from Taa II, forcing Galactus to spare Earth and exile Surfer.",
                "Human Torch, Reed Richards, Galactus, Silver Surfer",
            ),
        ],
    },
    {
        "Series Name": "The Korvac Saga (1978)",
        "Category": "Avengers Arc",
        "Year": "1978",
        "Parts": [
            (
                "How a Dying Half-Machine Fugitive Stole Galactus's Cosmic Power",
                "Michael Korvac breaks into Galactus's worldship Taa II and downloads near-omnipotent cosmic energy.",
                "Michael Korvac, Galactus, Guardians of the Galaxy",
            ),
            (
                "Why the Cosmic God Korvac Hid Inside a Quiet Queens Suburb",
                "Disguised as an ordinary neighbor named Michael, Korvac secretly reshapes fate while Avengers investigate.",
                "Michael Korvac, Carina, Captain America, Iron Man",
            ),
            (
                "The Secret Battle Where Starhawk Forgot Everything He Saw",
                "Cosmic hero Starhawk discovers Korvac's truth, gets defeated, and has the memory erased from his mind.",
                "Starhawk, Michael Korvac, Vance Astro, Avengers",
            ),
            (
                "The Slaughter on Forest Hills Lane — Korvac vs Every Avenger",
                "Thirty Avengers storm Korvac's house and Korvac kills almost every hero one by one in minutes.",
                "Michael Korvac, Thor, Iron Man, Captain America, Wonder Man",
            ),
            (
                "The Heartbreaking Hesitation That Made Korvac Undo Every Death",
                "Seeing fear in his wife Carina's eyes breaks Korvac's resolve, letting him die and revive the fallen Avengers.",
                "Michael Korvac, Carina, Moondragon, Thor",
            ),
        ],
    },
    {
        "Series Name": "Daredevil: Born Again (1986)",
        "Category": "Villain Origin",
        "Year": "1986",
        "Parts": [
            (
                "How Karen Page Sold Daredevil's Secret Identity for One Dose",
                "Desperate in Mexico, Karen Page trades Matt Murdock's identity, putting the clue in Kingpin's hands.",
                "Karen Page, Daredevil, Wilson Fisk (Kingpin)",
            ),
            (
                "How Kingpin Methodically Erased Matt Murdock's Entire Life",
                "Fisk freezes Matt's accounts, frames him for bribery, disbars him, and blows up his brownstone apartment.",
                "Kingpin, Matt Murdock, Foggy Nelson, Ben Urich",
            ),
            (
                "Broken in the Snow — How Matt Murdock Lost His Mind and Won Back His Soul",
                "Stabbed and left in a sunken cab, Matt reaches a church where Sister Maggie nurses him back from despair.",
                "Matt Murdock, Sister Maggie, Kingpin",
            ),
            (
                "Why Kingpin Unleashed Nuke With an American Flag on His Face",
                "Desperate to lure Daredevil out, Fisk unleashes unstable super-soldier Nuke across Hell's Kitchen.",
                "Nuke, Daredevil, Kingpin, Captain America",
            ),
            (
                "Captain America Uncovers the Conspiracy That Almost Broke New York",
                "Steve Rogers rescues Hell's Kitchen, confronts corrupt generals, and watches Matt reclaim his dignity.",
                "Captain America, Daredevil, Ben Urich, Kingpin",
            ),
        ],
    },
    {
        "Series Name": "Kraven's Last Hunt (1987)",
        "Category": "Villain Origin",
        "Year": "1987",
        "Parts": [
            (
                "Why Sergei Kravinoff Decided Only Killing Spider-Man Could Heal His Pride",
                "Aging and unhinged, Kraven stalks Spider-Man in a black-suited rainstorm to prove total superiority.",
                "Kraven the Hunter, Spider-Man, Mary Jane Watson",
            ),
            (
                "The Night Kraven Shot Spider-Man and Buried Him Alive",
                "Kraven drugs Spider-Man with a dart, seals him in a coffin underground, and puts on the black suit himself.",
                "Kraven the Hunter, Spider-Man",
            ),
            (
                "Two Weeks as Spider-Man — How Kraven Hunted Vermin Alone",
                "To surpass Peter Parker, Kraven stalks monstrous sewer cannibal Vermin whom Spider-Man once needed help to beat.",
                "Kraven the Hunter, Vermin",
            ),
            (
                "Clawing Out of the Grave — Peter Parker's Pure Willpower Moment",
                "Driven by thoughts of Mary Jane, Spider-Man breaks through six feet of rain-soaked earth after two weeks buried.",
                "Spider-Man, Mary Jane Watson, Kraven the Hunter",
            ),
            (
                "Why Kraven Freed Spider-Man and Ended His Own Hunt Forever",
                "Believing his honor fully restored, Kraven releases Vermin for Spider-Man to beat, then takes his own life.",
                "Kraven the Hunter, Spider-Man, Vermin",
            ),
        ],
    },
    {
        "Series Name": "Age of Apocalypse (1995)",
        "Category": "X-Men Saga",
        "Year": "1995",
        "Parts": [
            (
                "The Time-Travel Mistake That Killed Professor X Before the X-Men Existed",
                "Legion travels back to kill Magneto, accidentally slaying Charles Xavier and shattering reality.",
                "Legion, Professor X, Magneto, Bishop",
            ),
            (
                "Welcome to Apocalypse's America — Magneto Leads the Dark X-Men",
                "Without Xavier, Apocalypse conquers North America while Magneto forms the X-Men to protect humans and mutants.",
                "Apocalypse, Magneto, Rogue, Weapon X (Wolverine)",
            ),
            (
                "Only Bishop Remembered the Real Marvel Timeline — Nobody Believed Him",
                "Trapped out of time, Bishop wanders a ruined mutant empire hunting Magneto to fix history.",
                "Bishop, Magneto, Gambit, Sabretooth",
            ),
            (
                "Nate Grey X-Man — The Omega Mutant Engineered by Mr. Sinister",
                "Sinister splices Scott Summers and Jean Grey's DNA to grow a weapon strong enough to overthrow Apocalypse.",
                "Nate Grey, Mr. Sinister, Cyclops, Jean Grey",
            ),
            (
                "How Weapon X Lost His Hand and Dark Beast Escaped to Earth-616",
                "Cyclops blasts off Logan's hand while twisted Earth-295 villains plot survival across dimensions.",
                "Weapon X, Cyclops, Dark Beast, Holocaust",
            ),
            (
                "Magneto Rips Apocalypse in Half as Nuclear Missiles Reset Reality",
                "While Magneto destroys Apocalypse above New York, Bishop saves Xavier in the past to restore Earth-616.",
                "Magneto, Apocalypse, Bishop, Illyana Rasputin",
            ),
        ],
    },
    {
        "Series Name": "Annihilation: Conquest (2007)",
        "Category": "Cosmic Saga",
        "Year": "2007",
        "Parts": [
            (
                "How the Techno-Organic Phalanx Sealed Off the Entire Kree Galaxy",
                "Recovering from Annihilation, the Kree Empire falls overnight when the Phalanx hijacks its defense grid.",
                "Phalanx, Ronan the Accuser, Star-Lord, Nova",
            ),
            (
                "Star-Lord's Suicide Squad — The Birth of the Modern Guardians",
                "Peter Quill recruits Rocket, Groot, Mantis, and Bug into an expendable black-ops strike team on Hala.",
                "Star-Lord, Rocket Raccoon, Groot, Mantis",
            ),
            (
                "The Terrifying Reveal — Ultron Was Commanding the Entire Phalanx",
                "Abandoned in deep space after Annihilation, Ultron merges with the Phalanx hive mind and steals Adam Warlock's cocoon.",
                "Ultron, Adam Warlock, Star-Lord, Gamora",
            ),
            (
                "Groot's Sacrifice and Quasar's Quantum Sword Against Ultron",
                "A tiny twig of Groot regrows after burning the Spire, while Phyla-Vell wields the Quantum Bands against Ultron.",
                "Phyla-Vell, Groot, Rocket Raccoon, Ultron",
            ),
            (
                "How Wraith and Adam Warlock Shattered Ultron to Save the Cosmos",
                "Combining Exolon ghosts with Warlock's soul magic purges Ultron, inspiring Star-Lord to found the Guardians of the Galaxy.",
                "Adam Warlock, Ultron, Star-Lord, Nova, Phyla-Vell",
            ),
        ],
    },
    {
        "Series Name": "Avengers: Time Runs Out (2014)",
        "Category": "Avengers Arc",
        "Year": "2014",
        "Parts": [
            (
                "Eight Months Later — Why Steve Rogers Hunted Tony Stark Across Earth",
                "Captain America regains his erased Illuminati memories and commands S.H.I.E.L.D. to arrest his former friends.",
                "Steve Rogers, Iron Man, Reed Richards, Black Panther",
            ),
            (
                "How Sunspot Bought A.I.M. and Outsmarted Every World Leader",
                "Roberto Da Costa buys out villain organization A.I.M. and repurposes its tech to hunt the multiverse's killers.",
                "Sunspot, Cannonball, Smasher, Avengers",
            ),
            (
                "The Cabal — Thanos and Namor Destroyed Dying Worlds Without Mercy",
                "Refusing to watch Earth die, Namor frees Thanos and Proxima Midnight to blow up colliding alternate Earths.",
                "Namor, Thanos, Black Swan, Maximus, Terrax",
            ),
            (
                "The Last Stand of Hyperion and Thor Against the Beyonders",
                "Outside space-time, Hyperion and unworthy Odinson fight an endless swarm of Ivory Kings smiling into death.",
                "Thor Odinson, Hyperion, Beyonders",
            ),
            (
                "Superior Iron Man vs Captain America as the Final Incursion Strikes",
                "Seconds before Earth-616 collides with Ultimate Earth, Tony and Steve beat each other beneath falling Helicarriers.",
                "Iron Man, Steve Rogers, Reed Richards, Black Panther",
            ),
        ],
    },
    {
        "Series Name": "The Kree-Skrull War (1971)",
        "Category": "Cosmic Saga",
        "Year": "1971",
        "Parts": [
            (
                "How Three Avengers Accidentally Restarted an Ancient Alien War",
                "Captain Marvel's cosmic radiation lures Kree sentry robots and Skrull spies directly into Avengers Mansion.",
                "Captain Marvel (Mar-Vell), Vision, Scarlet Witch, Quicksilver",
            ),
            (
                "Ronan the Accuser's Plot to De-Evolve Earth Back to the Stone Age",
                "Exiled Kree zealot Ronan sets up a retro-evolution citadel in Antarctica to turn humanity into cavemen.",
                "Ronan the Accuser, Goliath (Clint Barton), Captain America, Iron Man",
            ),
            (
                "When Skrulls Framed Captain America and Disbanded the Avengers",
                "Shape-shifting Skrull infiltrators impersonate heroes on live television, turning the US government against the team.",
                "Super-Skrull, Captain America, Iron Man, Thor",
            ),
            (
                "Ant-Man's Shrinking Rescue Inside Vision's Synthetic Brain",
                "Hank Pym shrinks down inside a fatally damaged Vision to repair his solar jewel while Scarlet Witch and Rick Jones are captured.",
                "Hank Pym, Vision, Scarlet Witch, Rick Jones",
            ),
            (
                "How Rick Jones Summoned Golden Age Heroes With His Mind to End the War",
                "Awakened by the Supreme Intelligence, Rick Jones channels the Destiny Force to manifest 1940s legends and freeze both alien fleets.",
                "Rick Jones, Supreme Intelligence, Avengers, Captain America",
            ),
        ],
    },
]

REDACTED_FILES_FALLBACK: list[dict[str, str]] = [
    {
        "Case Name": "Operation Bernhard",
        "Year": "1942",
        "Category / Region": "WWII Espionage / Nazi Germany",
        "Core Mystery / Operation": "The SS forced Jewish master printers inside Sachsenhausen concentration camp to counterfeit millions of British pound notes.",
        "Key Twist & Verified Outcome": "The forgeries were so microscopic-perfect that the Bank of England had to redesign UK banknotes after the war.",
        "Video Hook / Angle": "Nazi counterfeiters forged 134 million pounds so flawlessly that Britain had to retire its own currency",
    },
    {
        "Case Name": "Operation St. Nazaire (Chariot)",
        "Year": "1942",
        "Category / Region": "Naval Commando Raid / France",
        "Core Mystery / Operation": "British commandos packed an old American destroyer with four tons of concealed time-delayed explosives and rammed a dry dock.",
        "Key Twist & Verified Outcome": "The hidden bomb detonated hours later while German officers inspected the ship, knocking out the Tirpitz dock for the rest of WWII.",
        "Video Hook / Angle": "Commandos rammed a floating bomb straight into Hitler's biggest dry dock and walked away before it blew up",
    },
    {
        "Case Name": "Stanislav Petrov Nuclear False Alarm",
        "Year": "1983",
        "Category / Region": "Cold War Crisis / Serpukhov-15 USSR",
        "Core Mystery / Operation": "Soviet early-warning satellites flashed maximum red alerts claiming five US Minuteman nuclear missiles were inbound.",
        "Key Twist & Verified Outcome": "Lieutenant Colonel Stanislav Petrov trusted his gut over the radar computer and ruled it a false alarm, preventing World War III.",
        "Video Hook / Angle": "One Soviet officer disobeyed nuclear protocol in 1983 and saved every person on Earth from annihilation",
    },
    {
        "Case Name": "Vasili Arkhipov Cuban Missile Standoff",
        "Year": "1962",
        "Category / Region": "Submarine Crisis / Sargasso Sea",
        "Core Mystery / Operation": "US Navy destroyers dropped depth charges on Soviet submarine B-59 whose officers thought nuclear war had already begun.",
        "Key Twist & Verified Outcome": "Two officers ordered a nuclear torpedo launch, but brigade chief Vasili Arkhipov refused his required consent and forced the sub to surface.",
        "Video Hook / Angle": "One man inside a suffocating submarine blocked a nuclear torpedo launch during the Cuban Missile Crisis",
    },
    {
        "Case Name": "Operation Chastise (Dambusters Raid)",
        "Year": "1943",
        "Category / Region": "Aerial Warfare / Ruhr Valley Germany",
        "Core Mystery / Operation": "British engineers invented a drum-shaped bomb designed to spin backward and skip across water like a flat pebble.",
        "Key Twist & Verified Outcome": "Lancaster bombers flew sixty feet off the water at night and breached two massive Ruhr dams feeding German steel plants.",
        "Video Hook / Angle": "Engineers built a spinning bouncing bomb to skip over torpedo nets and shatter Germany's wartime dams",
    },
    {
        "Case Name": "The Battle of Itter Castle",
        "Year": "1945",
        "Category / Region": "WWII Battle / Tyrol Austria",
        "Core Mystery / Operation": "Five days after Hitler's death, SS troops besieged an Austrian castle holding French prime ministers and generals.",
        "Key Twist & Verified Outcome": "American tankers fought shoulder-to-shoulder with anti-Nazi Wehrmacht soldiers and freed French prisoners to hold the castle.",
        "Video Hook / Angle": "In the strangest battle of World War II, American soldiers and German troops fought side by side against the SS",
    },
    {
        "Case Name": "Operation Opera (Osirak Strike)",
        "Year": "1981",
        "Category / Region": "Covert Air Strike / Baghdad Iraq",
        "Core Mystery / Operation": "Eight Israeli F-16 jets flew low across Saudi and Jordanian airspace in complete radio silence toward a French-built reactor.",
        "Key Twist & Verified Outcome": "Pilot Ilan Ramon and his squadron destroyed Saddam Hussein's reactor core in eighty seconds without losing a single jet.",
        "Video Hook / Angle": "Eight jets flew beneath hostile radar for six hundred miles and erased a nuclear reactor in eighty seconds",
    },
    {
        "Case Name": "Operation Ivy Bells",
        "Year": "1971",
        "Category / Region": "Submarine Espionage / Sea of Okhotsk",
        "Core Mystery / Operation": "US Navy divers left a nuclear-powered submarine at 400 feet to clamp a giant magnetic tape pod onto a Soviet military cable.",
        "Key Twist & Verified Outcome": "America read unencrypted Soviet Pacific missile telemetry for ten years until NSA traitor Ronald Pelton sold the secret to Moscow.",
        "Video Hook / Angle": "US Navy divers tapped an undersea Soviet military cable until one traitor sold the secret for thirty-five thousand dollars",
    },
    {
        "Case Name": "The Capture of U-110 Enigma Machine",
        "Year": "1941",
        "Category / Region": "Naval Intelligence / North Atlantic",
        "Core Mystery / Operation": "Royal Navy destroyers forced a German U-boat to surface so fast its crew abandoned ship thinking scuttling charges had blown.",
        "Key Twist & Verified Outcome": "British boarding party grabbed an intact Enigma cipher machine and current codebooks, letting Bletchley Park read U-boat traffic.",
        "Video Hook / Angle": "British sailors boarded a sinking German submarine and stole the intact Enigma machine that broke the Battle of the Atlantic",
    },
    {
        "Case Name": "The 1962 Alcatraz Escape",
        "Year": "1962",
        "Category / Region": "Prison Break / San Francisco Bay",
        "Core Mystery / Operation": "Frank Morris and the Anglin brothers chipped through salt-damaged concrete vents using spoons and built a raft from fifty raincoats.",
        "Key Twist & Verified Outcome": "They planted paper-mache dummy heads with real barbershop hair in their beds and vanished into icy bay currents forever.",
        "Video Hook / Angle": "Three inmates fooled Alcatraz guards with painted dummy heads and paddled into San Francisco Bay on a raincoat raft",
    },
    {
        "Case Name": "The Zimmermann Telegram Intercept",
        "Year": "1917",
        "Category / Region": "Cryptography / London & Washington",
        "Core Mystery / Operation": "Germany's foreign minister cabled Mexico proposing a military alliance to invade Texas, New Mexico, and Arizona.",
        "Key Twist & Verified Outcome": "British Room 40 codebreakers decrypted the cable in secret and staged a clever cover theft in Mexico so Germany never suspected.",
        "Video Hook / Angle": "One intercepted German telegram offering Texas to Mexico dragged the United States into World War I",
    },
    {
        "Case Name": "The Halifax Explosion",
        "Year": "1917",
        "Category / Region": "Maritime Catastrophe / Nova Scotia",
        "Core Mystery / Operation": "A French cargo ship packed with 2,900 tons of picric acid and TNT collided slowly with a relief vessel in Halifax Narrows.",
        "Key Twist & Verified Outcome": "Twenty minutes later, spectators watching the fire were hit by the largest human-made explosion before the atomic bomb.",
        "Video Hook / Angle": "A slow-motion harbor fender bender triggered the biggest man-made explosion before Hiroshima",
    },
    {
        "Case Name": "The Night Witches (588th Regiment)",
        "Year": "1942",
        "Category / Region": "Aerial Combat / Eastern Front USSR",
        "Core Mystery / Operation": "An all-female Soviet aviation unit flew slow wooden biplanes armed with zero parachutes and minimal radios behind German lines.",
        "Key Twist & Verified Outcome": "Pilots cut their engines at altitude and glided silently like broomsticks over enemy camps, dropping 23,000 tons of bombs.",
        "Video Hook / Angle": "All-female pilots turned off their engines midair in wooden biplanes so Nazi troops only heard wind before bombs hit",
    },
    {
        "Case Name": "Operation Fortitude (D-Day Ghost Plan)",
        "Year": "1944",
        "Category / Region": "WWII Deception / Southeast England",
        "Core Mystery / Operation": "Allied double agents led by Juan Pujol Garcia fed Berlin convincing reports of a massive phantom army commanded by George Patton.",
        "Key Twist & Verified Outcome": "Hitler held back panzer divisions around Pas-de-Calais for seven weeks even after Allied troops had already stormed Normandy.",
        "Video Hook / Angle": "A Spanish chicken farmer turned double agent convinced Hitler that D-Day was just a distraction",
    },
    {
        "Case Name": "The Colditz Glider Escape Plan",
        "Year": "1945",
        "Category / Region": "POW Escape / Saxony Germany",
        "Core Mystery / Operation": "Allied prisoners inside an inescapable hilltop castle secretly built a full two-seat wooden glider behind a false attic wall.",
        "Key Twist & Verified Outcome": "Crafted from bed slats and floorboards sealed with prison porridge, the glider sat ready to launch off the roof when US tanks arrived.",
        "Video Hook / Angle": "Allied prisoners built a full-size wooden glider from bed slats inside Nazi Germany's most secure fortress",
    },
    {
        "Case Name": "The Brink's-Mat Gold Bullion Heist",
        "Year": "1983",
        "Category / Region": "Heist / Heathrow Airport UK",
        "Core Mystery / Operation": "Armed robbers walked into a Heathrow warehouse expecting £3 million in foreign cash with an inside security guard's key.",
        "Key Twist & Verified Outcome": "They stumbled upon 6,800 gold bars worth £26 million, sparking decades of money laundering, gang wars, and melted bullion.",
        "Video Hook / Angle": "Robbers broke into a Heathrow warehouse for cash and accidentally walked out with three tons of solid gold",
    },
    {
        "Case Name": "The Sinking of HMS Royal Oak (U-47)",
        "Year": "1939",
        "Category / Region": "Submarine Raid / Scapa Flow Scotland",
        "Core Mystery / Operation": "German U-boat commander Gunther Prien steered his submarine on the surface through narrow sunken-ship blockades into Britain's main anchorage.",
        "Key Twist & Verified Outcome": "Prien sank battleship HMS Royal Oak at anchor and escaped before destroyers realized the blast came from inside the harbor.",
        "Video Hook / Angle": "A German submarine snuck inside Britain's safest naval fortress at midnight and sank a battleship at anchor",
    },
    {
        "Case Name": "Operation Frankton (Cockleshell Heroes)",
        "Year": "1942",
        "Category / Region": "Commando Raid / Bordeaux France",
        "Core Mystery / Operation": "Ten Royal Marines launched five folding canvas kayaks from a submarine and paddled 85 miles up a freezing river past German patrols.",
        "Key Twist & Verified Outcome": "Only two men survived the mission, yet their magnetic limpet mines damaged six Axis blockade runners in Bordeaux harbor.",
        "Video Hook / Angle": "Ten commandos paddled canvas kayaks eighty miles behind enemy lines to bomb Nazi cargo ships by hand",
    },
    {
        "Case Name": "The Tehran 1976 UFO Incident",
        "Year": "1976",
        "Category / Region": "Aviation Mystery / Tehran Iran",
        "Core Mystery / Operation": "Two Imperial Iranian Air Force F-4 Phantom interceptors scrambled to chase a brilliant multicolored object over the capital.",
        "Key Twist & Verified Outcome": "Every time a jet closed within 25 miles to fire an AIM-9 missile, its instruments, weapons, and radios died simultaneously.",
        "Video Hook / Angle": "A US Defense Intelligence file documented an Iranian fighter jet losing weapons and radar every time it locked onto a UFO",
    },
    {
        "Case Name": "The 1972 Andes Flight 571 Survival",
        "Year": "1972",
        "Category / Region": "Aviation Survival / Andes Mountains",
        "Core Mystery / Operation": "A chartered Uruguayan Air Force plane carrying a rugby team clipped a jagged ridge at 14,000 feet and vanished into glaciers.",
        "Key Twist & Verified Outcome": "After seventy-two days in subzero snow, two survivors hiked ten days over 15,000-foot peaks without gear to rescue fourteen teammates.",
        "Video Hook / Angle": "After ten weeks stranded in freezing Andes glaciers, two survivors climbed a mountain in rugby shoes to save their team",
    },
    {
        "Case Name": "The Ghost Ship SS Baychimo",
        "Year": "1931",
        "Category / Region": "Maritime Mystery / Beaufort Sea Alaska",
        "Core Mystery / Operation": "A 1,300-ton steel cargo steamer became trapped in Arctic pack ice, forcing its fur-trading crew to abandon ship in a blizzard.",
        "Key Twist & Verified Outcome": "Unmanned and unguided, the Baychimo refused to sink and drifted silently through Arctic storms for thirty-eight documented years.",
        "Video Hook / Angle": "An abandoned steel steamer drifted through deadly Arctic pack ice without a single sailor aboard for thirty-eight years",
    },
    {
        "Case Name": "The Wreck of the Edmund Fitzgerald",
        "Year": "1975",
        "Category / Region": "Maritime Tragedy / Lake Superior",
        "Core Mystery / Operation": "The 729-foot Great Lakes ore freighter sailed through hurricane-force November swells carrying 26,000 tons of taconite pellets.",
        "Key Twist & Verified Outcome": "Minutes after Captain McSorley radioed 'We are holding our own,' the giant ship vanished from radar without a distress call.",
        "Video Hook / Angle": "The largest ship on Lake Superior vanished off radar seconds after its captain radioed that everything was under control",
    },
    {
        "Case Name": "Operation Bolo (MiG Trap)",
        "Year": "1967",
        "Category / Region": "Aerial Warfare / North Vietnam",
        "Core Mystery / Operation": "North Vietnamese MiG-21 interceptors repeatedly ambushed slow bomb-laden F-105 Thunderchiefs while dodging American fighter escorts.",
        "Key Twist & Verified Outcome": "Colonel Robin Olds disguised F-4 Phantoms using exact F-105 radio calls and speed, luring MiG-21s into a trap and downing seven in minutes.",
        "Video Hook / Angle": "Air Force fighters mimicked vulnerable bombers on radar and wiped out nearly half of enemy jets in twelve minutes",
    },
    {
        "Case Name": "The Battle of Wizna (Polish Thermopylae)",
        "Year": "1939",
        "Category / Region": "WWII Last Stand / Poland",
        "Core Mystery / Operation": "Seven hundred twenty Polish defenders inside concrete bunkers blocked Heinz Guderian's 42,000-man panzer corps at the Narew River.",
        "Key Twist & Verified Outcome": "Captain Wladyslaw Raginis swore never to leave his bunker alive and held the crossing for three days against 60-to-1 odds.",
        "Video Hook / Angle": "Seven hundred soldiers stalled forty-two thousand Nazi troops and three hundred tanks for three straight days",
    },
    {
        "Case Name": "The K-19 Nuclear Reactor Crisis",
        "Year": "1961",
        "Category / Region": "Naval Crisis / North Atlantic",
        "Core Mystery / Operation": "The Soviet Union's first ballistic nuclear submarine suffered a primary cooling pipe burst far at sea, sending reactor heat soaring toward meltdown.",
        "Key Twist & Verified Outcome": "Eight crewmen entered the lethal unshielded core compartment with makeshift welding hoses to save the ship and prevent a diplomatic explosion.",
        "Video Hook / Angle": "Soviet sailors walked straight into an unshielded nuclear reactor to stop their submarine from melting down in NATO waters",
    },
    {
        "Case Name": "The 1986 Lake Nyos Silent Killer",
        "Year": "1986",
        "Category / Region": "Natural Mystery / Cameroon",
        "Core Mystery / Operation": "Overnight, 1,746 villagers and 3,500 livestock near a quiet volcanic crater lake collapsed without a single wound or sign of struggle.",
        "Key Twist & Verified Outcome": "A rare limnic eruption had released 300,000 tons of trapped carbon dioxide from the lakebed, creating an invisible suffocating cloud.",
        "Video Hook / Angle": "A tranquil volcanic lake silently released an invisible gas cloud overnight that suffocated an entire valley in minutes",
    },
    {
        "Case Name": "Operation Greif (Commando Disguise)",
        "Year": "1944",
        "Category / Region": "WWII Espionage / Ardennes Belgium",
        "Core Mystery / Operation": "German commando Otto Skorzeny dressed English-speaking troops in stolen US uniforms and captured jeeps ahead of the Battle of the Bulge.",
        "Key Twist & Verified Outcome": "Captured infiltrators sparked such paranoia that US checkpoints quizzed even General Omar Bradley on baseball trivia.",
        "Video Hook / Angle": "Nazi spies in American uniforms caused such chaos that US guards detained their own generals over baseball trivia",
    },
    {
        "Case Name": "The Great Molasses Flood of 1919",
        "Year": "1919",
        "Category / Region": "Historical Disaster / Boston USA",
        "Core Mystery / Operation": "A poorly riveted five-story steel tank holding 2.3 million gallons of fermented molasses ruptured in Boston's North End.",
        "Key Twist & Verified Outcome": "A 25-foot wall of thick molasses roared through streets at 35 miles per hour, crushing buildings and derailing an elevated train.",
        "Video Hook / Angle": "A two-million-gallon tank burst in Boston and sent a twenty-five-foot tidal wave of molasses tearing down city streets",
    },
    {
        "Case Name": "The Oleg Penkovsky Double Life",
        "Year": "1961",
        "Category / Region": "Cold War Espionage / Moscow USSR",
        "Core Mystery / Operation": "Senior Soviet military intelligence colonel Oleg Penkovsky approached British and American agents carrying a briefcase of nuclear secrets.",
        "Key Twist & Verified Outcome": "His 5,000 microfilmed pages showed Kennedy that Khrushchev lacked missile parity, giving the US decisive leverage in 1962.",
        "Video Hook / Angle": "The highest-ranking Soviet spy ever recruited handed America the exact nuclear blueprints needed during the Cuban Missile Crisis",
    },
    {
        "Case Name": "The 1914 Christmas Truce",
        "Year": "1914",
        "Category / Region": "WWI History / Flanders Trenches",
        "Core Mystery / Operation": "Five months into brutal trench warfare, German soldiers lit tiny candles and sang carols across frozen No Man's Land on Christmas Eve.",
        "Key Twist & Verified Outcome": "British and German troops climbed unarmed from opposing trenches to bury their dead, trade rations, and play impromptu soccer.",
        "Video Hook / Angle": "Enemies climbed out of muddy World War I trenches on Christmas morning to trade cigarettes and play football together",
    },
    {
        "Case Name": "The Oak Island Money Pit",
        "Year": "1795",
        "Category / Region": "Treasure Mystery / Nova Scotia Canada",
        "Core Mystery / Operation": "Teenagers spotted a sunken depression under an old oak block-and-tackle and dug down past oak platforms placed every ten feet.",
        "Key Twist & Verified Outcome": "At ninety feet they hit a stone cipher and ocean flood tunnels engineered to drown anyone who dug deeper.",
        "Video Hook / Angle": "Diggers uncovered a stone cipher and booby-trapped flood tunnels ninety feet beneath a Canadian island",
    },
    {
        "Case Name": "The Kola Superdeep Borehole",
        "Year": "1989",
        "Category / Region": "Cold War Science / Murmansk USSR",
        "Core Mystery / Operation": "Soviet geologists drilled straight down into the Earth's crust inside the Arctic Circle chasing the deepest hole in history.",
        "Key Twist & Verified Outcome": "At 40,230 feet they found microscopic 2-billion-year-old fossils and unexpected liquid water before 356-degree heat stopped the drill.",
        "Video Hook / Angle": "Soviet scientists drilled seven and a half miles straight down until extreme heat and trapped water forced them to seal it",
    },
    {
        "Case Name": "The Battle of Karansebes Mystery",
        "Year": "1788",
        "Category / Region": "Military Blunder / Banat Austria",
        "Core Mystery / Operation": "Ten thousand Austrian Habsburg troops pitched camp beside a river while scouting ahead for an approaching Ottoman army.",
        "Key Twist & Verified Outcome": "A drunken brawl over schnapps triggered multilingual friendly fire so chaotic the Austrian army fled after fighting itself all night.",
        "Video Hook / Angle": "An army of a hundred thousand soldiers routed itself in one night over a barrel of schnapps without seeing an enemy",
    },
    {
        "Case Name": "The 1965 Kecksburg Acorn Crash",
        "Year": "1965",
        "Category / Region": "Unexplained Mystery / Pennsylvania USA",
        "Core Mystery / Operation": "A blazing fireball streaked across six states before crashing into the woods outside Kecksburg as residents described a bronze acorn craft.",
        "Key Twist & Verified Outcome": "US military trucks sealed the forest roads within hours and hauled away a tarped flatbed load before calling it a meteor.",
        "Video Hook / Angle": "Witnesses found a metallic acorn-shaped craft with strange symbols in the woods right before the military sealed the town",
    },
    {
        "Case Name": "Operation Nemesis Secret Network",
        "Year": "1921",
        "Category / Region": "Covert Justice / Berlin & Europe",
        "Core Mystery / Operation": "Following World War I, Armenian survivors built a quiet intelligence network to track former Ottoman leaders hiding under fake aliases.",
        "Key Twist & Verified Outcome": "In Berlin, Soghomon Tehlirian executed Talaat Pasha in daylight, leading a German jury to acquit him after hearing genocide testimony.",
        "Video Hook / Angle": "A covert survivor network hunted fugitive war architects across Europe and walked away acquitted in a Berlin courtroom",
    },
    {
        "Case Name": "The Escape from Sobibor Uprising",
        "Year": "1943",
        "Category / Region": "WWII Resistance / Occupied Poland",
        "Core Mystery / Operation": "Soviet POW Alexander Pechersky and Polish inmates planned a precision revolt inside one of Nazi Germany's deadliest extermination camps.",
        "Key Twist & Verified Outcome": "Prisoners silently eliminated twelve SS guards in one hour using decoy fittings and led 300 captives across the minefield.",
        "Video Hook / Angle": "Camp prisoners used fake uniform fittings to eliminate SS guards in sixty minutes and lead a mass breakout",
    },
]


# ---------------------------------------------------------------------------
# Helpers: credentials, text normalization, and schema validation
# ---------------------------------------------------------------------------


def _load_google_credentials() -> service_account.Credentials:
    """Load service account credentials from env JSON, base64 JSON, or file."""
    raw_secret = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_secret:
        info = _parse_service_account_secret(raw_secret)
        return service_account.Credentials.from_service_account_info(
            info, scopes=SHEETS_SCOPES
        )

    cred_file = (
        os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
        or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    )
    if cred_file and Path(cred_file).is_file():
        return service_account.Credentials.from_service_account_file(
            cred_file, scopes=SHEETS_SCOPES
        )

    raise RuntimeError(
        "Missing Google Sheets credentials. Set GOOGLE_SERVICE_ACCOUNT_JSON "
        "(JSON string or base64) or GOOGLE_APPLICATION_CREDENTIALS."
    )


def _parse_service_account_secret(raw_secret: str) -> dict[str, Any]:
    """Parse raw JSON, base64-encoded JSON, or file path into a dict."""
    if raw_secret.startswith("{"):
        return json.loads(raw_secret)

    possible_path = Path(raw_secret)
    if possible_path.is_file():
        return json.loads(possible_path.read_text(encoding="utf-8"))

    try:
        decoded = base64.b64decode(raw_secret).decode("utf-8")
        return json.loads(decoded)
    except Exception as exc:
        raise RuntimeError(
            "GOOGLE_SERVICE_ACCOUNT_JSON is neither valid JSON, base64 JSON, "
            "nor an existing file path."
        ) from exc


def _execute_with_retry(request: Any, max_attempts: int = 4) -> Any:
    """Execute a Google API request with exponential backoff for transient errors."""
    for attempt in range(1, max_attempts + 1):
        try:
            return request.execute()
        except HttpError as err:
            status = getattr(err.resp, "status", None)
            if status not in RETRYABLE_HTTP_STATUSES or attempt == max_attempts:
                raise
            delay = 2 ** (attempt - 1)
            LOGGER.warning(
                "Transient Google API HTTP %s (attempt %d/%d); retrying in %ds",
                status,
                attempt,
                max_attempts,
                delay,
            )
            time.sleep(delay)
        except OSError as err:
            if attempt == max_attempts:
                raise
            delay = 2 ** (attempt - 1)
            LOGGER.warning(
                "Transient network error (%s, attempt %d/%d); retrying in %ds",
                err,
                attempt,
                max_attempts,
                delay,
            )
            time.sleep(delay)
    raise RuntimeError("Unreachable retry loop exit")


def _normalize_text(text: str) -> str:
    """Normalize titles/topics for duplicate detection."""
    cleaned = str(text).lower().replace("&", " and ")
    cleaned = re.sub(r"['’`]", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _significant_tokens(normalized: str) -> set[str]:
    """Extract informative tokens for fuzzy overlap comparison."""
    return {
        tok
        for tok in normalized.split()
        if (len(tok) >= 3 or tok.isdigit()) and tok not in STOPWORDS
    }


def _is_duplicate_title(candidate: str, existing_norms: list[str]) -> bool:
    """Return True if candidate matches or closely duplicates any existing title."""
    cand_norm = _normalize_text(candidate)
    if not cand_norm:
        return True

    cand_nums = re.findall(r"\d+", cand_norm)
    cand_tokens = _significant_tokens(cand_norm)
    for existing in existing_norms:
        if cand_norm == existing:
            return True
        existing_nums = re.findall(r"\d+", existing)
        if cand_nums and existing_nums and cand_nums != existing_nums:
            # Distinct article/section/year numbers represent separate topics.
            continue
        if difflib.SequenceMatcher(None, cand_norm, existing).ratio() >= 0.85:
            return True
        existing_tokens = _significant_tokens(existing)
        if cand_tokens and existing_tokens:
            overlap = len(cand_tokens & existing_tokens)
            union = len(cand_tokens | existing_tokens)
            if union > 0 and (overlap / union) >= 0.80:
                return True
    return False


def _clean_cell_text(value: Any) -> str:
    """Clean cell text and strip wrapping whitespace."""
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text


def _coerce_enum(value: str, allowed: tuple[str, ...]) -> str | None:
    """Match a string to an allowed enum value case-insensitively."""
    norm = _clean_cell_text(value).lower()
    for option in allowed:
        if norm == option.lower():
            return option
    for option in allowed:
        if option.lower() in norm or norm in option.lower():
            return option
    return None


def _parse_sr_no(value: Any) -> int | None:
    """Extract an integer serial number from a cell value if numeric."""
    text = _clean_cell_text(value)
    if not text:
        return None
    if re.fullmatch(r"\d+(\.0+)?", text):
        return int(float(text))
    return None


def _validate_and_normalize_item(
    channel_name: str, raw_item: dict[str, Any]
) -> dict[str, str] | None:
    """Validate and normalize one generated topic dictionary for a channel."""
    if not isinstance(raw_item, dict):
        return None

    if channel_name == "WonderTale Kids":
        return _validate_wondertale(raw_item)
    if channel_name == "Lex India":
        return _validate_lex_india(raw_item)
    if channel_name == "Earth-616-Explained":
        return _validate_earth616(raw_item)
    if channel_name == "The Redacted Files":
        return _validate_redacted(raw_item)
    raise ValueError(f"Unsupported channel configuration: {channel_name}")


def _validate_wondertale(raw_item: dict[str, Any]) -> dict[str, str] | None:
    series = _coerce_enum(raw_item.get("Series", ""), WONDERTALE_SERIES)
    setting = _coerce_enum(raw_item.get("Setting", ""), WONDERTALE_SETTINGS)
    title = _clean_cell_text(raw_item.get("Title", ""))
    moral = _clean_cell_text(raw_item.get("Moral", ""))
    notes = _clean_cell_text(raw_item.get("Notes", ""))
    if not (series and setting and title and moral and notes):
        return None

    raw_chars = _clean_cell_text(raw_item.get("Characters", ""))
    char_parts = [
        c.strip().lower().replace(" ", "_")
        for c in re.split(r"[,;/]+", raw_chars)
        if c.strip()
    ]
    valid_chars: list[str] = []
    for ch in char_parts:
        if ch in WONDERTALE_CHARACTERS and ch not in valid_chars:
            valid_chars.append(ch)
    if len(valid_chars) < 2:
        return None
    valid_chars = valid_chars[:3]

    return {
        "Series": series,
        "Title": title,
        "Moral": moral,
        "Characters": ", ".join(valid_chars),
        "Setting": setting,
        "Status": "Pending",
        "Notes": notes,
        "YouTube_ID": "",
        "YouTube_URL": "",
        "Published_At": "",
    }


def _validate_lex_india(raw_item: dict[str, Any]) -> dict[str, str] | None:
    topic = _clean_cell_text(raw_item.get("Topic / Subject", ""))
    category = _coerce_enum(raw_item.get("Category", ""), LEX_CATEGORIES)
    duration = _clean_cell_text(raw_item.get("Target Duration", ""))
    seo_title = _clean_cell_text(raw_item.get("SEO YouTube Title", ""))
    sections = _clean_cell_text(raw_item.get("Core Sections / Articles Covered", ""))
    outline = _clean_cell_text(raw_item.get("Video Hook & 5-Step Chapter Outline", ""))
    thumb = _clean_cell_text(raw_item.get("Thumbnail Text Idea", ""))
    related = _clean_cell_text(raw_item.get("Related Short to Link", ""))

    if not all([topic, category, duration, seo_title, sections, outline, thumb, related]):
        return None

    if "min" not in duration.lower():
        duration = f"{duration} min"

    has_steps = all(f"{step}." in outline for step in range(1, 6))
    if not has_steps:
        return None
    if not outline.lower().startswith("hook:"):
        outline = f"Hook: {outline}"

    return {
        "Topic / Subject": topic,
        "Category": category,
        "Target Duration": duration,
        "SEO YouTube Title": seo_title,
        "Core Sections / Articles Covered": sections,
        "Video Hook & 5-Step Chapter Outline": outline,
        "Thumbnail Text Idea": thumb,
        "Related Short to Link": related,
        "Publish Day": "",  # Set deterministically after batch assembly
        "Status": "Pending",
    }


def _validate_earth616(raw_item: dict[str, Any]) -> dict[str, str] | None:
    series = _clean_cell_text(raw_item.get("Series Name", ""))
    part = _clean_cell_text(raw_item.get("Part", ""))
    topic = _clean_cell_text(raw_item.get("Topic", ""))
    category = _clean_cell_text(raw_item.get("Category", ""))
    year = _clean_cell_text(raw_item.get("Year", ""))
    notes = _clean_cell_text(raw_item.get("Notes", ""))
    chars = _clean_cell_text(raw_item.get("Primary Characters", ""))

    if not all([series, part, topic, category, year, notes, chars]):
        return None

    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", year)
    if not year_match:
        return None

    return {
        "Series Name": series,
        "Part": part,
        "Topic": topic,
        "Category": category,
        "Year": year_match.group(1),
        "Status": "Pending",
        "Notes": notes,
        "Primary Characters": chars,
        "YouTube_ID": "",
        "YouTube_URL": "",
        "Published_At": "",
    }


def _validate_redacted(raw_item: dict[str, Any]) -> dict[str, str] | None:
    case_name = _clean_cell_text(raw_item.get("Case Name", ""))
    year = _clean_cell_text(raw_item.get("Year", ""))
    cat_region = _clean_cell_text(raw_item.get("Category / Region", ""))
    mystery = _clean_cell_text(raw_item.get("Core Mystery / Operation", ""))
    twist = _clean_cell_text(raw_item.get("Key Twist & Verified Outcome", ""))
    hook = _clean_cell_text(raw_item.get("Video Hook / Angle", ""))

    if not all([case_name, year, cat_region, mystery, twist, hook]):
        return None

    if "/" not in cat_region:
        cat_region = f"{cat_region} / Global"

    return {
        "Case Name": case_name,
        "Year": year,
        "Category / Region": cat_region,
        "Core Mystery / Operation": mystery,
        "Key Twist & Verified Outcome": twist,
        "Video Hook / Angle": hook,
        "Status": "Pending",
    }


# ---------------------------------------------------------------------------
# Gemini generation (15-topic batches, gemini-2.5-flash -> gemini-2.0-flash)
# ---------------------------------------------------------------------------


def _plan_arc_sizes(total: int) -> list[int]:
    """Partition total into cohesive 4-to-6-part arc sizes when total >= 4."""
    if total <= 0:
        return []
    if total < 4:
        return [total]
    if total in (4, 5, 6):
        return [total]
    if total == 7:
        return [4, 3]

    num_arcs = max(2, round(total / 5))
    while num_arcs * 4 > total:
        num_arcs -= 1
    while num_arcs * 6 < total:
        num_arcs += 1

    base, rem = divmod(total, num_arcs)
    return [base + (1 if idx < rem else 0) for idx in range(num_arcs)]


def _editable_columns_for_prompt(channel: dict[str, Any]) -> list[str]:
    """Columns the LLM should generate (excludes auto-managed columns)."""
    skip = {"Sr. No.", "Status", "Publish Day"} | AUTO_EMPTY_COLUMNS
    return [col for col in channel["columns"] if col not in skip]


def _build_gemini_response_schema(columns: list[str]) -> dict[str, Any]:
    """Build JSON schema enforcing a list of objects with exact column keys."""
    properties = {col: {"type": "string"} for col in columns}
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": properties,
            "required": columns,
        },
    }


def _build_channel_prompt(
    channel: dict[str, Any],
    batch_size: int,
    avoid_titles: list[str],
    avoid_series: list[str],
) -> str:
    """Create a strict, channel-specific prompt for one Gemini batch."""
    editable_cols = _editable_columns_for_prompt(channel)
    recent_avoid = avoid_titles[-120:]
    avoid_block = "\n".join(f"- {t}" for t in recent_avoid) if recent_avoid else "(none)"

    extra_constraints = ""
    if channel["channel_name"] == "Earth-616-Explained":
        arc_sizes = _plan_arc_sizes(batch_size)
        arc_desc = ", ".join(str(s) for s in arc_sizes)
        series_block = (
            "\n".join(f"- {s}" for s in avoid_series[-60:]) if avoid_series else "(none)"
        )
        extra_constraints = (
            f"\nARC GROUPING REQUIREMENT:\n"
            f"- Group the {batch_size} rows into {len(arc_sizes)} complete, cohesive Marvel Earth-616 story arcs "
            f"with exact part counts [{arc_desc}].\n"
            f"- For each arc of N parts, set 'Part' strictly as 'Part 1 of N', 'Part 2 of N', ..., 'Part N of N'.\n"
            f"- Do NOT reuse any existing Series Name listed below:\n{series_block}\n"
        )
    elif channel["channel_name"] == "Lex India":
        extra_constraints = (
            "\nADDITIONAL FORMAT CHECKS:\n"
            "- 'Category' MUST be exactly one of: Constitutional Law, Criminal Law, Citizen Rights, Judicial System.\n"
            "- 'Video Hook & 5-Step Chapter Outline' MUST follow: 'Hook: ... 1. ... 2. ... 3. ... 4. ... 5. ...'.\n"
            "- 'Related Short to Link' should reference a crisp landmark case or related short topic.\n"
        )
    elif channel["channel_name"] == "WonderTale Kids":
        extra_constraints = (
            "\nADDITIONAL FORMAT CHECKS:\n"
            "- 'Series' MUST be one of: Woodland Friends, Cozy Cottage Tales, Magic Woods Fables, Starry Night Tales.\n"
            "- 'Characters' MUST be 2 or 3 comma-separated keys from: fox_cub, little_bear, wise_owl, sunny_bunny, star_buddy.\n"
            "- 'Setting' MUST be one of: sunny_meadow, starry_night, cozy_cottage, magic_woods.\n"
        )

    return (
        f"You are generating exactly {batch_size} brand-new, non-duplicate YouTube content topics "
        f"for channel '{channel['channel_name']}' ({channel['handle']}).\n\n"
        f"NICHE: {channel['niche']}\n"
        f"TONE & RULES: {channel['tone_and_rules']}\n"
        f"{extra_constraints}\n"
        f"JSON OUTPUT KEYS (exact spelling required for every object): {json.dumps(editable_cols)}\n"
        f"Return a JSON array of exactly {batch_size} objects with zero placeholders, zero 'TBD', "
        f"and zero markdown outside JSON.\n\n"
        f"EXISTING TITLES TO NEVER REPEAT OR REPHRASE:\n{avoid_block}\n"
    )


def _extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    """Parse JSON array cleanly from Gemini output text."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("Expected JSON array from Gemini response")
    return data


def _request_gemini_batch(
    client: genai.Client,
    channel: dict[str, Any],
    batch_size: int,
    avoid_titles: list[str],
    avoid_series: list[str],
) -> tuple[list[dict[str, Any]], str]:
    """Call Gemini with model fallback: gemini-2.5-flash -> gemini-2.0-flash."""
    editable_cols = _editable_columns_for_prompt(channel)
    prompt = _build_channel_prompt(channel, batch_size, avoid_titles, avoid_series)
    schema = _build_gemini_response_schema(editable_cols)
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_json_schema=schema,
        temperature=0.85,
    )

    last_error: Exception | None = None
    for model_name in GEMINI_MODELS:
        for attempt in range(1, 3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                if not response.text:
                    raise ValueError("Empty response text")
                items = _extract_json_array(response.text)
                if not items:
                    raise ValueError("Gemini returned empty array")
                return items, model_name
            except Exception as exc:
                last_error = exc
                LOGGER.warning(
                    "Gemini model %s failed for %s (attempt %d/2): %s",
                    model_name,
                    channel["channel_name"],
                    attempt,
                    exc,
                )
                if attempt == 1:
                    time.sleep(2)

    raise RuntimeError(f"All Gemini models failed: {last_error}")


def _fit_earth616_arc_slice(arc_len: int, remaining_slots: int) -> int | None:
    """Choose a valid 4-to-6-part slice length that avoids unpartitionable leftovers."""
    if remaining_slots <= 0 or arc_len <= 0:
        return None
    if remaining_slots < 4 or remaining_slots == 7:
        return min(arc_len, remaining_slots)
    if arc_len < 4:
        return None

    max_take = min(arc_len, 6, remaining_slots)
    for take in range(max_take, 3, -1):
        leftover = remaining_slots - take
        if leftover not in (1, 2, 3, 7):
            return take
    return None


def _accept_earth616_arcs(
    candidate_arcs: list[tuple[str, list[dict[str, str]]]],
    existing_norm_titles: list[str],
    existing_norm_series: list[str],
    max_needed: int,
) -> tuple[list[dict[str, str]], list[str]]:
    """Accept cohesive non-duplicate Earth-616 arcs up to max_needed rows."""
    accepted: list[dict[str, str]] = []
    accepted_series: list[str] = []

    for series_name, arc_items in candidate_arcs:
        remaining_slots = max_needed - len(accepted)
        if remaining_slots <= 0:
            break
        series_norm = _normalize_text(series_name)
        if _is_duplicate_title(series_name, existing_norm_series):
            continue

        take = _fit_earth616_arc_slice(len(arc_items), remaining_slots)
        if take is None:
            continue
        chosen_items = [dict(item) for item in arc_items[:take]]

        arc_norms: list[str] = []
        has_dup = False
        for item in chosen_items:
            if _is_duplicate_title(item["Topic"], existing_norm_titles + arc_norms):
                has_dup = True
                break
            arc_norms.append(_normalize_text(item["Topic"]))
        if has_dup:
            continue

        total_parts = len(chosen_items)
        for idx, item in enumerate(chosen_items, start=1):
            item["Part"] = f"Part {idx} of {total_parts}"
        accepted.extend(chosen_items)
        existing_norm_titles.extend(arc_norms)
        existing_norm_series.append(series_norm)
        accepted_series.append(series_name)

    return accepted, accepted_series


def _filter_earth616_arcs(
    raw_items: list[dict[str, Any]],
    existing_norm_titles: list[str],
    existing_norm_series: list[str],
    max_needed: int,
) -> tuple[list[dict[str, str]], list[str]]:
    """Validate Earth-616 Gemini items as complete cohesive arcs without duplicates."""
    grouped: dict[str, list[dict[str, str]]] = {}
    order: list[str] = []

    for raw in raw_items:
        item = _validate_earth616(raw)
        if not item:
            continue
        series_name = item["Series Name"]
        if series_name not in grouped:
            grouped[series_name] = []
            order.append(series_name)
        grouped[series_name].append(item)

    candidate_arcs = [(name, grouped[name]) for name in order]
    return _accept_earth616_arcs(
        candidate_arcs, existing_norm_titles, existing_norm_series, max_needed
    )


def _collect_gemini_topics(
    client: genai.Client,
    channel: dict[str, Any],
    refill_count: int,
    existing_titles: list[str],
    existing_series: list[str],
) -> tuple[list[dict[str, str]], set[str]]:
    """Generate up to refill_count validated, non-duplicate rows in 15-topic batches."""
    channel_name = channel["channel_name"]
    title_col = channel["title_column"]
    existing_norms = [_normalize_text(t) for t in existing_titles if _clean_cell_text(t)]
    series_norms = [_normalize_text(s) for s in existing_series if _clean_cell_text(s)]
    avoid_titles = list(existing_titles)
    avoid_series = list(existing_series)

    collected: list[dict[str, str]] = []
    models_used: set[str] = set()
    max_rounds = max(3, (refill_count // GEMINI_BATCH_SIZE) + 2)

    for _ in range(max_rounds):
        needed = refill_count - len(collected)
        if needed <= 0:
            break
        batch_size = min(GEMINI_BATCH_SIZE, needed)
        raw_items, model_used = _request_gemini_batch(
            client, channel, batch_size, avoid_titles, avoid_series
        )
        models_used.add(model_used)

        if channel_name == "Earth-616-Explained":
            valid_items, new_series = _filter_earth616_arcs(
                raw_items, existing_norms, series_norms, needed
            )
            collected.extend(valid_items)
            avoid_titles.extend(item[title_col] for item in valid_items)
            avoid_series.extend(new_series)
            continue

        for raw in raw_items:
            if len(collected) >= refill_count:
                break
            validated = _validate_and_normalize_item(channel_name, raw)
            if not validated:
                continue
            title_val = validated[title_col]
            if _is_duplicate_title(title_val, existing_norms):
                continue
            existing_norms.append(_normalize_text(title_val))
            avoid_titles.append(title_val)
            collected.append(validated)

    return collected, models_used


# ---------------------------------------------------------------------------
# Deterministic fallback assembly
# ---------------------------------------------------------------------------


def _get_fallback_rows(
    channel_name: str,
    title_column: str,
    count_needed: int,
    existing_titles: list[str],
    existing_series: list[str],
) -> list[dict[str, str]]:
    """Pull validated, non-duplicate curated rows from deterministic fallback banks."""
    if count_needed <= 0:
        return []

    existing_norms = [_normalize_text(t) for t in existing_titles if _clean_cell_text(t)]
    series_norms = [_normalize_text(s) for s in existing_series if _clean_cell_text(s)]

    if channel_name == "Earth-616-Explained":
        return _fallback_earth616_rows(count_needed, existing_norms, series_norms)

    bank_map = {
        "WonderTale Kids": WONDERTALE_FALLBACK,
        "Lex India": LEX_INDIA_FALLBACK,
        "The Redacted Files": REDACTED_FILES_FALLBACK,
    }
    bank = bank_map[channel_name]
    selected: list[dict[str, str]] = []
    for entry in bank:
        if len(selected) >= count_needed:
            break
        validated = _validate_and_normalize_item(channel_name, entry)
        if not validated:
            continue
        title_val = validated[title_column]
        if _is_duplicate_title(title_val, existing_norms):
            continue
        existing_norms.append(_normalize_text(title_val))
        selected.append(validated)

    return selected


def _fallback_earth616_rows(
    count_needed: int,
    existing_norms: list[str],
    series_norms: list[str],
) -> list[dict[str, str]]:
    """Assemble cohesive Earth-616 arcs from the curated fallback bank."""
    candidate_arcs: list[tuple[str, list[dict[str, str]]]] = []
    for arc in EARTH616_FALLBACK_ARCS:
        parts = arc["Parts"]
        total_parts = len(parts)
        rows = [
            {
                "Series Name": arc["Series Name"],
                "Part": f"Part {idx} of {total_parts}",
                "Topic": topic,
                "Category": arc["Category"],
                "Year": arc["Year"],
                "Status": "Pending",
                "Notes": notes,
                "Primary Characters": chars,
                "YouTube_ID": "",
                "YouTube_URL": "",
                "Published_At": "",
            }
            for idx, (topic, notes, chars) in enumerate(parts, start=1)
        ]
        candidate_arcs.append((arc["Series Name"], rows))

    selected, _ = _accept_earth616_arcs(
        candidate_arcs, existing_norms, series_norms, count_needed
    )
    return selected


# ---------------------------------------------------------------------------
# Spreadsheet read/write & orchestration
# ---------------------------------------------------------------------------


def _next_publish_day(last_publish_day: str) -> str:
    """Return the alternating Lex India publish day following last_publish_day."""
    norm = _clean_cell_text(last_publish_day).lower()
    if norm == "wednesday":
        return "Sunday"
    return "Wednesday"


def _finalize_rows_for_sheet(
    channel: dict[str, Any],
    items: list[dict[str, str]],
    headers: list[str],
    start_sr_no: int,
    last_publish_day: str,
) -> list[list[Any]]:
    """Populate sequential Sr. No., alternating Publish Day, and exact column layout."""
    is_lex = channel["channel_name"] == "Lex India"
    current_day = _next_publish_day(last_publish_day)
    sheet_rows: list[list[Any]] = []

    for offset, item in enumerate(items):
        row_dict = dict(item)
        row_dict["Sr. No."] = start_sr_no + offset
        row_dict["Status"] = "Pending"
        for col in AUTO_EMPTY_COLUMNS:
            if col in headers:
                row_dict[col] = ""
        if is_lex:
            row_dict["Publish Day"] = current_day
            current_day = _next_publish_day(current_day)

        ordered_row = [row_dict.get(col, "") for col in headers]
        sheet_rows.append(ordered_row)

    return sheet_rows


def _resolve_spreadsheet_id(channel: dict[str, Any]) -> str:
    """Resolve spreadsheet ID from inline config or configured environment variable."""
    direct = _clean_cell_text(channel.get("spreadsheet_id", ""))
    if direct:
        return direct
    env_name = _clean_cell_text(channel.get("spreadsheet_id_env", ""))
    if env_name:
        from_env = os.environ.get(env_name, "").strip()
        if from_env:
            return from_env
    raise RuntimeError(
        f"Missing spreadsheet ID for '{channel.get('channel_name', 'unknown')}'. "
        f"Set env/secret '{env_name or 'spreadsheet_id'}'."
    )


def _inspect_sheet(
    sheets_service: Any, channel: dict[str, Any]
) -> tuple[list[str], int, int, int, list[str], list[str], str]:
    """Read sheet rows and extract counts, max Sr. No., titles, and last Publish Day."""
    spreadsheet_id = _resolve_spreadsheet_id(channel)
    tab_name = channel["tab_name"]
    range_name = f"'{tab_name}'!A1:ZZ"

    req = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=range_name)
    )
    result = _execute_with_retry(req)
    raw_rows: list[list[Any]] = result.get("values", [])
    if not raw_rows:
        raise RuntimeError(
            f"Tab '{tab_name}' for {channel['channel_name']} is empty."
        )

    headers = [_clean_cell_text(col) for col in raw_rows[0]]
    missing_cols = [col for col in channel["columns"] if col not in headers]
    if missing_cols:
        raise RuntimeError(
            f"Tab '{tab_name}' missing expected columns: {missing_cols}"
        )

    col_idx = {col: idx for idx, col in enumerate(headers)}
    status_i = col_idx["Status"]
    title_i = col_idx[channel["title_column"]]
    sr_i = col_idx.get("Sr. No.")
    series_i = col_idx.get("Series Name")
    publish_day_i = col_idx.get("Publish Day")

    data_rows = [
        row for row in raw_rows[1:] if any(_clean_cell_text(cell) for cell in row)
    ]

    pending_count = 0
    max_sr_no = 0
    existing_titles: list[str] = []
    existing_series: list[str] = []
    last_publish_day = ""

    for row in data_rows:
        status_val = (
            _clean_cell_text(row[status_i]) if status_i < len(row) else ""
        ).lower()
        if status_val == "pending":
            pending_count += 1

        if title_i < len(row):
            title_val = _clean_cell_text(row[title_i])
            if title_val:
                existing_titles.append(title_val)

        if series_i is not None and series_i < len(row):
            series_val = _clean_cell_text(row[series_i])
            if series_val and series_val not in existing_series:
                existing_series.append(series_val)

        if sr_i is not None and sr_i < len(row):
            parsed_sr = _parse_sr_no(row[sr_i])
            if parsed_sr is not None and parsed_sr > max_sr_no:
                max_sr_no = parsed_sr

        if publish_day_i is not None and publish_day_i < len(row):
            day_val = _clean_cell_text(row[publish_day_i])
            if day_val:
                last_publish_day = day_val

    if max_sr_no == 0:
        max_sr_no = len(data_rows)

    return (
        headers,
        len(data_rows),
        pending_count,
        max_sr_no,
        existing_titles,
        existing_series,
        last_publish_day,
    )


def _append_rows_to_sheet(
    sheets_service: Any,
    channel: dict[str, Any],
    rows: list[list[Any]],
) -> None:
    """Append schema-exact rows to the target spreadsheet tab."""
    if not rows:
        return
    spreadsheet_id = _resolve_spreadsheet_id(channel)
    req = (
        sheets_service.spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range=f"'{channel['tab_name']}'!A1",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        )
    )
    _execute_with_retry(req)


def _generate_topics_with_fallback(
    gemini_client: genai.Client | None,
    channel: dict[str, Any],
    refill_count: int,
    existing_titles: list[str],
    existing_series: list[str],
) -> tuple[list[dict[str, str]], str]:
    """Generate refill_count topics using Gemini batches and deterministic fallback."""
    collected: list[dict[str, str]] = []
    sources: list[str] = []

    if gemini_client is not None:
        try:
            gemini_items, models_used = _collect_gemini_topics(
                gemini_client,
                channel,
                refill_count,
                existing_titles,
                existing_series,
            )
            collected.extend(gemini_items)
            if models_used:
                sources.extend(sorted(models_used))
        except Exception as exc:
            LOGGER.warning(
                "Gemini generation failed for %s (%s); activating deterministic fallback.",
                channel["channel_name"],
                exc,
            )
    else:
        LOGGER.warning(
            "GEMINI_API_KEY not set; using deterministic fallback for %s.",
            channel["channel_name"],
        )

    deficit = refill_count - len(collected)
    if deficit > 0:
        title_col = channel["title_column"]
        combined_titles = existing_titles + [item[title_col] for item in collected]
        combined_series = existing_series + [
            item["Series Name"]
            for item in collected
            if "Series Name" in item and item["Series Name"]
        ]
        fallback_items = _get_fallback_rows(
            channel["channel_name"],
            title_col,
            deficit,
            combined_titles,
            combined_series,
        )
        if fallback_items:
            collected.extend(fallback_items)
            sources.append("deterministic-fallback")

    source_label = " + ".join(sources) if sources else "none"
    return collected[:refill_count], source_label


def _process_channel(
    sheets_service: Any,
    gemini_client: genai.Client | None,
    channel: dict[str, Any],
    min_pending: int,
    refill_count: int,
    dry_run: bool,
) -> ChannelRunResult:
    """Check one channel spreadsheet and replenish if pending < min_pending."""
    name = channel["channel_name"]
    handle = channel["handle"]
    try:
        (
            headers,
            total_rows,
            pending_before,
            max_sr_no,
            existing_titles,
            existing_series,
            last_publish_day,
        ) = _inspect_sheet(sheets_service, channel)
    except Exception as exc:
        LOGGER.error("Failed reading %s (%s): %s", name, handle, exc)
        return ChannelRunResult(
            channel_name=name,
            handle=handle,
            total_rows=0,
            pending_before=0,
            appended_count=0,
            pending_after=0,
            source="-",
            action="Read Error",
            error=str(exc),
        )

    LOGGER.info(
        "%s (%s): total=%d, pending=%d, threshold=%d",
        name,
        handle,
        total_rows,
        pending_before,
        min_pending,
    )

    if pending_before >= min_pending:
        return ChannelRunResult(
            channel_name=name,
            handle=handle,
            total_rows=total_rows,
            pending_before=pending_before,
            appended_count=0,
            pending_after=pending_before,
            source="-",
            action=f"Skipped (Pending {pending_before} >= {min_pending})",
        )

    items, source_label = _generate_topics_with_fallback(
        gemini_client,
        channel,
        refill_count,
        existing_titles,
        existing_series,
    )

    if not items:
        msg = "No new unique topics generated from Gemini or fallback."
        LOGGER.error("%s: %s", name, msg)
        return ChannelRunResult(
            channel_name=name,
            handle=handle,
            total_rows=total_rows,
            pending_before=pending_before,
            appended_count=0,
            pending_after=pending_before,
            source=source_label,
            action="Generation Empty",
            error=msg,
        )

    if len(items) < refill_count:
        LOGGER.warning(
            "%s: requested %d topics, generated %d unique topics.",
            name,
            refill_count,
            len(items),
        )

    rows_to_append = _finalize_rows_for_sheet(
        channel,
        items,
        headers,
        start_sr_no=max_sr_no + 1,
        last_publish_day=last_publish_day,
    )

    if dry_run:
        LOGGER.info(
            "[DRY RUN] Would append %d rows to %s (%s) starting Sr. No. %d via %s",
            len(rows_to_append),
            name,
            channel["tab_name"],
            max_sr_no + 1,
            source_label,
        )
        return ChannelRunResult(
            channel_name=name,
            handle=handle,
            total_rows=total_rows,
            pending_before=pending_before,
            appended_count=len(rows_to_append),
            pending_after=pending_before + len(rows_to_append),
            source=source_label,
            action=f"Dry Run (Would append {len(rows_to_append)})",
        )

    try:
        _append_rows_to_sheet(sheets_service, channel, rows_to_append)
    except Exception as exc:
        LOGGER.error("Failed appending to %s (%s): %s", name, handle, exc)
        return ChannelRunResult(
            channel_name=name,
            handle=handle,
            total_rows=total_rows,
            pending_before=pending_before,
            appended_count=0,
            pending_after=pending_before,
            source=source_label,
            action="Append Error",
            error=str(exc),
        )

    LOGGER.info(
        "Appended %d rows to %s (%s) starting Sr. No. %d via %s",
        len(rows_to_append),
        name,
        channel["tab_name"],
        max_sr_no + 1,
        source_label,
    )
    return ChannelRunResult(
        channel_name=name,
        handle=handle,
        total_rows=total_rows,
        pending_before=pending_before,
        appended_count=len(rows_to_append),
        pending_after=pending_before + len(rows_to_append),
        source=source_label,
        action=f"Appended {len(rows_to_append)} rows",
    )


def _write_summary(results: list[ChannelRunResult], min_pending: int, refill_count: int) -> None:
    """Log summary table and write Markdown summary to GITHUB_STEP_SUMMARY if set."""
    lines = [
        f"## YouTube Sheets Replenisher Report (threshold < {min_pending}, refill = {refill_count})",
        "",
        "| Channel | Handle | Existing | Pending Before | Appended | Pending After | Source | Action |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for r in results:
        lines.append(
            f"| {r.channel_name} | {r.handle} | {r.total_rows} | {r.pending_before} | "
            f"{r.appended_count} | {r.pending_after} | {r.source} | {r.action} |"
        )

    summary_text = "\n".join(lines)
    LOGGER.info("\n%s", summary_text)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary_text + "\n")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI flags with environment variable defaults."""
    parser = argparse.ArgumentParser(
        description="Check YouTube Google Sheets Pending rows and replenish automatically."
    )
    parser.add_argument(
        "--config",
        default="channels.json",
        help="Path to channels.json configuration file",
    )
    parser.add_argument(
        "--min-pending",
        type=int,
        default=None,
        help="Override min_pending_threshold (or MIN_PENDING env var)",
    )
    parser.add_argument(
        "--refill-count",
        type=int,
        default=None,
        help="Override refill_count (or REFILL_COUNT env var)",
    )
    parser.add_argument(
        "--channel",
        default=None,
        help="Optional channel_name or handle filter to process only one sheet",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=os.environ.get("DRY_RUN", "").strip().lower() == "true",
        help="Inspect and generate topics without appending to Google Sheets",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point for checking and replenishing all configured sheets."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = _parse_args(argv)

    config_path = Path(args.config)
    if not config_path.is_file():
        LOGGER.error("Config file not found: %s", config_path)
        return 1

    config = json.loads(config_path.read_text(encoding="utf-8"))
    env_min = os.environ.get("MIN_PENDING", "").strip()
    env_refill = os.environ.get("REFILL_COUNT", "").strip()

    min_pending = (
        args.min_pending
        if args.min_pending is not None
        else (int(env_min) if env_min else int(config.get("min_pending_threshold", 5)))
    )
    refill_count = (
        args.refill_count
        if args.refill_count is not None
        else (int(env_refill) if env_refill else int(config.get("refill_count", 30)))
    )
    if min_pending < 1 or refill_count < 1:
        LOGGER.error("min_pending and refill_count must be positive integers.")
        return 1

    channels = config.get("channels", [])
    if args.channel:
        needle = args.channel.strip().lower()
        channels = [
            ch
            for ch in channels
            if ch["channel_name"].lower() == needle or ch["handle"].lower() == needle
        ]
        if not channels:
            LOGGER.error("No channel matched filter: %s", args.channel)
            return 1

    try:
        creds = _load_google_credentials()
        sheets_service = build("sheets", "v4", credentials=creds, cache_discovery=False)
    except Exception as exc:
        LOGGER.error("Google Sheets authentication setup failed: %s", exc)
        return 1

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_client = genai.Client(api_key=gemini_key) if gemini_key else None

    results: list[ChannelRunResult] = []
    for channel in channels:
        result = _process_channel(
            sheets_service=sheets_service,
            gemini_client=gemini_client,
            channel=channel,
            min_pending=min_pending,
            refill_count=refill_count,
            dry_run=args.dry_run,
        )
        results.append(result)

    _write_summary(results, min_pending=min_pending, refill_count=refill_count)
    failures = [r for r in results if r.error]
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
