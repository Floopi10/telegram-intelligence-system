"""What may leave a closed group: the words of a fixed list and amounts, nothing else.

A list of what to hide (names, @usernames, links) always misses something: "Anna from Moonfrog, call me"
has no sign a rule could catch. So the text is built the other way round: a word stays only when it is
on the list below, a number only when it is money, an audience size or a plain small count. Everything
else, in any language, becomes "~". Firsay needs only these words to read the facts of the ask.
"""
from __future__ import annotations

import re

GAP = "~"

WORDS = frozenset("""
a an the and or but for to of in on at with from by per as if is are am was be been being it its this that these those there here
we our us i my me you your they their who what which when where why how any anyone anybody someone somebody all every each some many
more most less than only also just now today tomorrow asap soon new next first long short term full part time not no yes please
hey hi hello guys gm team everyone re ve ll s t m d im do does did have has had can could would should must let lets
looking look seeking seek searching search need needs needed want wants wanted require required hiring hire recruiting recruit
find get offer offers offering paying pay pays paid payment payments budget rate rates price fee fees cost deal deals
buy buying sell selling interested open available apply dm message contact reach send share drop post posts tweet tweets thread threads
video videos stream streams review reviews reel reels story stories space spaces repost reposts comment comments content
week weekly month monthly day daily year years hour hours budgeted fixed flat
kol kols influencer influencers creator creators ambassador ambassadors shiller shillers raider raiders caller callers streamer streamers
youtuber youtubers clipper clippers writer writers designer designers editor editors animator illustrator freelancer freelance
developer developers dev devs engineer engineers auditor auditors moderator moderators mod mods marketer marketers agency agencies
partner partners partnership partnerships collab collabs collaboration collaborations collaborate integration integrations
investor investors investment invest raise raising raised round seed pre preseed private public strategic series funding fund funds vc vcs angel angels
market maker makers making liquidity mm listing listings list listed exchange exchanges cex dex tier audit audits security contract contracts smart
marketing growth promotion promote promo campaign campaigns launch launches launching launched presale sale tge ido ieo airdrop airdrops ama amas mainnet testnet
project projects startup protocol platform product app wallet wallets token tokens coin coins memecoin memecoins meme memes nft nfts mint minting
crypto cryptocurrency web3 blockchain onchain chain defi gamefi gaming game games rwa depin ai agent agents dao prediction trading trader traders perp perps
solana sol ethereum eth bnb bsc binance base ton sui arbitrum polygon bitcoin btc usdt usdc usd
chinese china cn korean korea turkish turkey vietnamese vietnam indian india indonesian indonesia russian russia cis spanish latam
african africa nigerian nigeria japanese japan english european europe asian asia arabic mena global worldwide region language speaking
twitter x tiktok youtube instagram telegram discord reddit farcaster follower followers sub subs subscriber subscribers view views
audience engagement active real organic niche experience experienced proven portfolio strong good best quality serious
bd business development head lead manager management community work working job jobs vacancy vacancies position role salary remote
cv resume fulltime parttime opportunity service services provide provides help helping client clients
giveaway prize pool reward rewards draw program affiliate affiliates referral commission ugc eligible
signal signals vote votes voters kyc accounts account verified bank cash wire transfer transfers profit guaranteed simple tasks daily payouts
building built build build-out creating create make made strategy method way kind type
about after before over under up out up-to between around minimum min least plus free
ищем ищу ищет нужен нужна нужны нужно требуется требуются для на в и или с от до за по из к у не мы наш наша нашего нашей я мой вы ваш
проект проекта проекту проекты токен токена токенов мемкоин мемкоина крипто криптопроект криптопроекта блокчейн биржа биржи биржу листинг
инфлюенсер инфлюенсеры инфлюенсеров блогер блогеры блогеров колов амбассадор амбассадоры амбассадоров автор авторы авторов
партнер партнёр партнеры партнёры партнеров партнёров сотрудничество инвестор инвесторы инвесторов маркетмейкер маркетмейкера
разработчик разработчики разработчиков дизайнер дизайнера дизайнеры маркетолог маркетолога аудит аудита
бюджет оплата оплатой платим оплачиваем пост поста посты постов видео неделю месяц день
подписчик подписчика подписчики подписчиков аудитория аудиторией русскоязычный русскоязычные русскоязычных
запуск запуска запуском пресейл пресейла долгосрочно долгосрочное долгосрочная кампания кампании кампанию продвижение продвижения
розыгрыш раздача халява призовой фонд вакансия работа зарплата
""".split())

MONEY = r"\d{1,3}(?:,\d{3})*(?:\d{1,4})?(?:\.\d{1,2})?(?:\s?[kKmM](?!\w))?(?!\w)"
AMOUNT = rf"\$\s?{MONEY}(?:\s?[-–]\s?\$?\s?{MONEY})?"
SIZE = r"(?<![\w.])\d{1,3}\s?[kK]\b\+?"
COUNT = r"(?<![\w.,+-])\d{1,3}(?![\w.,-]*\d)"
TOKEN = re.compile(rf"(?P<keep>{AMOUNT}|{SIZE})"
                   rf"|(?P<hide>https?://\S+|www\.\S+|\S*@\S+|[$#]?\w+(?:[._/-]\w+)*[._/]\w+|#\w+|\$[A-Za-z]\w*)"
                   # letters and digits in one word: a wallet, a handle, an invite code
                   rf"|(?P<code>(?=\w*\d)(?=\w*[^\W\d])\w+)"
                   rf"|(?P<word>[^\W\d_]+)|(?P<count>{COUNT})|(?P<mark>[.,!?:;'’%()+/\-–\n])|(?P<space>\s+)|(?P<other>.)", re.DOTALL)
LONG_DIGITS = re.compile(r"\+?\d[\d\s().-]{6,}\d")


def _no_phones(text: str) -> str:
    """A long run of digits is a phone or a card number, unless it is money."""
    return LONG_DIGITS.sub(lambda m: m.group(0) if text[max(0, m.start() - 2):m.start()].strip().endswith("$") else GAP, text)


def scrub(text: str) -> str:
    out: list[str] = []
    for match in TOKEN.finditer(_no_phones(text)):
        kind, value = match.lastgroup, match.group(0)
        if kind == "hide":
            # "post/video" and "web3.gaming" are joined words; a link or a handle never is only list words
            parts = re.split(r"([/-])", value)
            fine = "@" not in value and "." not in value and all(part in "/-" or part.lower() in WORDS for part in parts)
            out.append(value if fine else GAP)
        elif kind in {"word", "code"}:
            out.append(value if value.lower() in WORDS else GAP)
        elif kind == "space":
            out.append("\n" if "\n" in value else " ")
        elif kind == "other":
            out.append(GAP if value.isalnum() else " ")
        else:
            out.append(value)
    joined = re.sub(r"~(?:[\s'’-]*~)+", GAP, "".join(out))
    return re.sub(r"[ \t]+", " ", joined).strip()
