from __future__ import annotations

import unittest

from offer_parser.firsay_asks import ask_kind
from offer_parser.need_asks import need_kind


class NeedAsksTest(unittest.TestCase):
    def test_asks(self):
        for text, kind in (
            ("We are looking for a market maker for our token before TGE", "market_maker"),
            ("Looking for smart contract audit, any recommendations?", "audit"),
            ("Need a solidity developer for a DeFi protocol", "builders"),
            ("Hi, we need a marketing agency for our presale launch", "marketing"),
            ("our project needs CEX listing, who has a contact", "listing"),
            ("Ищем дизайнера для крипто проекта", "creative"),
            ("I am looking for a solidity developer for my project", "builders"),
            ("seeking strategic partners for our new L2", "partners"),
        ):
            self.assertEqual(need_kind(text), kind, text)

    def test_sellers_and_job_hunters_are_no_asks(self):
        for text in (
            "I'm a solidity developer looking for a project", "We are a marketing agency, looking for clients", "If you need a market maker, DM me",
            "Are you looking for a designer? DM me", "I am looking for a job as a marketer", "We provide smart contract audit", "Who needs a developer?",
            "Ищу работу, я разработчик", "The market maker dumped again", "Full-time marketing manager needed, open roles below: looking for marketer",
        ):
            self.assertEqual(need_kind(text), "", text)

    def test_the_kind_goes_to_firsay(self):
        self.assertEqual(ask_kind("need: audit"), "audit")
        self.assertEqual(ask_kind("kol: AI"), "kols")


if __name__ == "__main__":
    unittest.main()
