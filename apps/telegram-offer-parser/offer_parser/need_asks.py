"""Asks for services other than KOLs: "looking for a market maker", "need a smart contract audit".

They go only to Firsay's ask feed (item_kind "ask"): no alert, no Radar, no digest. Firsay checks
each one again with its own stricter rules, so this filter only has to be cheap and keep sellers out.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from .kol_offers import NOT_A_GIG, SCAM, SELLER

LOGGER = logging.getLogger(__name__)
ITEM_KIND = "ask"
MAX_CHARS = 700
MAX_AGE_DAYS = 14

ASK = (r"(?:\b(?:looking|searching|hunting) for|\bseeking|\b(?:we|i|our (?:project|team|token)) (?:\w+ )?(?:need|needs|require|want)|^\W*(?:need|wanted|urgent(?:ly)? need)\b"
       r"|\b(?:any(?:one|body)|who) (?:can )?(?:know|knows|recommend|help with)|(?:^|\s)(?:ищу|ищем|нужен|нужна|нужны|нужно|требуется|посоветуйте|порекомендуйте|подскажите))")
SERVICES: tuple[tuple[str, str], ...] = (
    ("market_maker", r"market[- ]?mak(?:er|ers|ing)|\bMMs?\b|маркет[- ]?мейк\w*"),
    ("listing", r"(?:cex|dex|exchange|token|tier ?\d) listings?|listing (?:on|manager|agent|contact|partner)|get listed|листинг\w*"),
    ("audit", r"audit(?:s|ors?)?|аудит\w*"),
    ("marketing", r"marketing (?:agency|agencies|team|partner|help|lead|expert|manager|guy)|marketers?|marketing|growth (?:agency|hacker|lead|partner)|маркетолог\w*|маркетинг\w*"),
    ("investors", r"investors?|\bvcs?\b|angels?|funding|инвестор\w*"),
    ("bd", r"\bbds?\b|business development|biz ?dev"),
    ("creative", r"(?:graphic |web |ui |ux |ui/ux |motion |logo )?designers?|video editors?|animators?|illustrators?|artists?|дизайнер\w*|монтаж[её]р\w*"),
    ("builders", r"(?:\w+ )?(?:developers?|devs?\b|engineers?|programmers?)|разработчик\w*|программист\w*"),
    ("partners", r"partners?\b|partnerships?|collabs?\b|collaborations?|партн[её]р\w*"),
)
PATTERNS = tuple((kind, re.compile(rf"{ASK}[^.\n!?]{{0,45}}?(?:\b(?:{words}))", re.IGNORECASE)) for kind, words in SERVICES)
OFFERS = re.compile(
    r"\blooking for (?:a |an |new |my next )?(?:job|work|role|gig|position|opportunit\w+|clients?|projects?)\b|\bi(?:'m| am) (?!looking|searching|seeking|hunting|in need)(?:a |an )?(?:\w+ ){0,3}(?:developer|dev|designer|"
    r"marketer|auditor|engineer|editor|artist|bd|manager)\b|\bwe(?:'re| are) (?!looking|searching|seeking|hunting|in need)(?:a |an )?(?:\w+ ){0,3}(?:agency|studio|firm|team of|market maker)\b|\bavailable for\b|\bopen to work\b|"
    r"\bwe (?:provide|offer|help|do)\b|\bi (?:provide|offer|help|do|can)\b|\bif (?:you|anyone|your)\b|\b(?:are|do) you (?:looking|need|searching)\b|\bwho needs?\b|\bишу работу\b|\bищу работу\b|\bnot looking\b|\bstop looking\b",
    re.IGNORECASE)


def need_kind(text: str) -> str:
    """The service asked for, or "" when the message is no ask."""
    clean = " ".join(str(text or "").replace("’", "'").replace("‘", "'").split())
    if not 15 <= len(clean) <= MAX_CHARS or OFFERS.search(clean) or any(p.search(clean) for p in (*SCAM, *SELLER)):
        return ""
    # a project before its presale is a real asker here, unlike in the KOL stream
    if any(p.search(re.sub(r"\bpresale\b", " ", clean, flags=re.IGNORECASE)) for p in NOT_A_GIG):
        return ""
    hits = [(match.end(), kind) for kind, pattern in PATTERNS if (match := pattern.search(clean))]
    return min(hits)[1] if hits else ""


def need_record(chat_id: int, message_id: int, title: str, author: str, date: datetime, text: str, url: str | None, kind: str):
    from .storage import OfferRecord

    return OfferRecord(chat_id=chat_id, message_id=message_id, chat_title=title, sender_id=None,
                       sender_name=f"@{author}" if author else "неизвестно", message_date=date.astimezone(timezone.utc),
                       text=text, score=1, matched_rules=f"need: {kind}", compensation="", source_url=url)


async def process_need(pipeline, event, text: str, title: str) -> bool:
    kind = need_kind(text)
    if not kind or datetime.now(timezone.utc) - event.date.astimezone(timezone.utc) > timedelta(days=MAX_AGE_DAYS):
        return False
    from .kol_pipeline import message_url

    chat = await event.get_chat()
    if getattr(chat, "broadcast", False) and not getattr(chat, "megagroup", False):
        return False  # a channel post is an ad or news, not somebody's ask
    sender = getattr(event, "sender", None)
    author = sender if isinstance(sender, str) else str(getattr(sender, "username", "") or "")
    url = message_url(event.chat_id, getattr(chat, "username", None), event.id)
    storage = pipeline.knowledge_storage or pipeline.storage
    return storage.save_unique(need_record(event.chat_id, event.id, title, author, event.date, text, url, kind), ITEM_KIND)[0]
