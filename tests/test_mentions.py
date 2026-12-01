"""X @handles -> Bluesky mentions: matching, refusing on doubt, rewriting, and facets."""
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from atproto import client_utils

from xthread2social import mentions
from xthread2social.cli import mention_map, mention_names
from xthread2social.mentions import Match, Resolver, mentioned, names_match, swap
from xthread2social.model import Thread, Tweet
from xthread2social.read_syndication import walk
from xthread2social.targets import render
from xthread2social.textutil import build_richtext_with_mentions, glen

RAW = json.loads((pathlib.Path(__file__).parent / "fixtures/nthngdy_raw.json").read_text())


def actor(handle, name="", bio="", did=None):
    return {"handle": handle, "did": did or f"did:plc:{handle.split('.')[0]}",
            "displayName": name, "description": bio}


class FakeAppView:
    """Stands in for the public AppView: profiles by handle, search results by query."""

    def __init__(self, profiles=(), search=None, down=False):
        self.profiles = {p["handle"]: p for p in profiles}
        self.search = search or {}
        self.down = down
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, dict(params)))
        if self.down:
            return None
        if method == "app.bsky.actor.getProfile":
            return self.profiles.get(params["actor"], {})
        return {"actors": self.search.get(params["q"], [])}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"XTHREAD2SOCIAL_NO_LOOKUP": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def resolver(self, view, overrides=""):
        (self.dir / "handles").write_text(overrides)
        return Resolver(get=view, overrides=self.dir / "handles", cache=self.dir / "c.json")


class TestFinding(unittest.TestCase):
    def test_mentions_skip_emails_urls_and_qualified_handles(self):
        text = ("thanks @yanaiela and @atticusg! mail a@b.com, see "
                "https://mastodon.social/@foo and @bar.bsky.social, cc @yanaiela.")
        self.assertEqual(mentioned(text), ["yanaiela", "atticusg"])

    def test_swap_rewrites_only_resolved_handles(self):
        self.assertEqual(swap("by @Yanaiela and @atticusg.", {"yanaiela": "yanai.bsky.social"}),
                         "by @yanai.bsky.social and @atticusg.")

    def test_names_match_ignores_case_accents_emoji_and_taglines(self):
        self.assertTrue(names_match("Yanai Elazar", "yanai elazar 🦋"))
        self.assertTrue(names_match("Hal Daumé III", "Hal Daume III"))
        self.assertTrue(names_match("James Michaelov | Oxford", "James Michaelov"))
        self.assertTrue(names_match("Dr. Jane Doe (she/her)", "Jane Doe"))
        self.assertFalse(names_match("Jing Huang", "Grace Jing Huang"))
        self.assertFalse(names_match("", ""))


class TestResolve(Base):
    def test_same_handle_needs_the_same_name(self):
        view = FakeAppView([actor("jamichaelov.bsky.social", "James Michaelov")])
        m = self.resolver(view).resolve("jamichaelov", "James Michaelov")
        self.assertEqual((m.handle, m.how), ("jamichaelov.bsky.social", "same handle"))

    def test_same_handle_with_another_name_is_refused(self):
        """The real atticusg.bsky.social has no name and no posts - not evidence enough."""
        view = FakeAppView([actor("atticusg.bsky.social", "")])
        self.assertIsNone(self.resolver(view).resolve("atticusg", "Atticus Geiger"))

    def test_same_handle_whose_bio_links_the_x_account(self):
        view = FakeAppView([actor("nn.bsky.social", "nn", bio="also at x.com/NN")])
        self.assertEqual(self.resolver(view).resolve("nn", "Someone Else").how, "same handle")

    def test_name_search_finds_a_different_handle(self):
        view = FakeAppView(search={"Yanai Elazar": [
            actor("yanai.bsky.social", "Yanai Elazar"),
            actor("itaiyanai.bsky.social", "Itai Yanai")]})
        m = self.resolver(view).resolve("yanaiela", "Yanai Elazar")
        self.assertEqual((m.handle, m.how), ("yanai.bsky.social", "name search"))

    def test_two_people_with_the_name_is_no_match(self):
        view = FakeAppView(search={"Jing Huang": [
            actor("jing-huang.bsky.social", "Jing Huang"),
            actor("jinghuang98.bsky.social", "Jing Huang")]})
        self.assertIsNone(self.resolver(view).resolve("jhuang", "Jing Huang"))

    def test_two_with_the_name_but_one_links_the_x_account(self):
        view = FakeAppView(search={"Jing Huang": [
            actor("jing-huang.bsky.social", "Jing Huang"),
            actor("jh.bsky.social", "Jing Huang", bio="twitter.com/jhuang")]})
        self.assertEqual(self.resolver(view).resolve("jhuang", "Jing Huang").handle,
                         "jh.bsky.social")

    def test_a_one_word_name_is_never_searched(self):
        view = FakeAppView(search={"Prince": [actor("prince.example", "Prince")]})
        self.assertIsNone(self.resolver(view).resolve("prince123", "Prince"))
        self.assertNotIn("app.bsky.actor.searchActors", [c[0] for c in view.calls])

    def test_override_wins_and_dash_blocks(self):
        view = FakeAppView([actor("real.example.com", "Whoever"),
                            actor("yanaiela.bsky.social", "Yanai Elazar")])
        r = self.resolver(view, "# mine\n@YanaiEla = real.example.com\natticusg = -\n")
        self.assertEqual(r.resolve("yanaiela", "Yanai Elazar").how, "override")
        self.assertIsNone(r.resolve("atticusg", "Atticus Geiger"))
        self.assertEqual(view.calls, [("app.bsky.actor.getProfile",
                                       {"actor": "real.example.com"})])

    def test_answers_are_cached_and_misses_expire_sooner(self):
        view = FakeAppView([actor("jamichaelov.bsky.social", "James Michaelov")])
        now = [1000.0]
        r = Resolver(get=view, overrides=self.dir / "none", cache=self.dir / "c.json",
                     now=lambda: now[0])
        r.resolve("jamichaelov", "James Michaelov")
        r.resolve("nobody", "No Body")
        n = len(view.calls)
        r2 = Resolver(get=view, overrides=self.dir / "none", cache=self.dir / "c.json",
                      now=lambda: now[0])
        self.assertTrue(r2.resolve("jamichaelov", "James Michaelov").how.startswith("cache"))
        self.assertIsNone(r2.resolve("nobody", "No Body"))
        self.assertEqual(len(view.calls), n)
        now[0] += mentions.MISS_TTL + 1             # the miss is asked again, the hit is not
        r3 = Resolver(get=view, overrides=self.dir / "none", cache=self.dir / "c.json",
                      now=lambda: now[0])
        r3.resolve("jamichaelov", "James Michaelov")
        r3.resolve("nobody", "No Body")
        self.assertEqual([c[1].get("actor") for c in view.calls[n:]][:1],
                         ["nobody.bsky.social"])

    def test_an_unreachable_appview_is_not_remembered_as_a_miss(self):
        r = self.resolver(FakeAppView(down=True))
        self.assertIsNone(r.resolve("jamichaelov", "James Michaelov"))
        self.assertFalse((self.dir / "c.json").exists())

    def test_no_lookup_env_turns_everything_off(self):
        view = FakeAppView([actor("jamichaelov.bsky.social", "James Michaelov")])
        with mock.patch.dict(os.environ, {"XTHREAD2SOCIAL_NO_LOOKUP": "1"}):
            self.assertIsNone(self.resolver(view).resolve("jamichaelov", "James Michaelov"))
        self.assertEqual(view.calls, [])


class TestThread(Base):
    def thread(self):
        t1 = Tweet("1", "New paper with @yanaiela and @atticusg on phases.", "jamichaelov",
                   names={"yanaiela": "Yanai Elazar", "atticusg": "Atticus Geiger",
                          "jamichaelov": "James Michaelov"})
        t2 = Tweet("2", "Thanks @yanaiela!", "jamichaelov")
        return Thread("jamichaelov", [t1, t2], source_url="https://x.com/jamichaelov/status/1")

    def mmap(self):
        return {"yanaiela": Match("yanai.bsky.social", "did:plc:yanai", "name search"),
                "atticusg": None,
                "jamichaelov": Match("jamichaelov.bsky.social", "did:plc:jm", "same handle")}

    def test_reader_keeps_the_display_names_of_mentions_and_author(self):
        chain = walk("2090073048565072360", "2090073045146677693",
                     fetcher=lambda i: RAW[i], pause=0)
        names = mention_names(Thread(chain[0].author, chain))
        self.assertEqual(names["yoavartzi"], "Yoav Artzi")
        self.assertEqual(names["nthngdy"], "Nathan Godey")

    def test_bluesky_render_rewrites_text_credit_and_attribution(self):
        units = render(self.thread(), "bluesky", attribution="\n\n— x-post from @jamichaelov x",
                       credit=["\n\n🔁 x-post from @jamichaelov"], mentions=self.mmap())
        first, last = units[0]["text"], units[-1]["text"]
        self.assertIn("@yanai.bsky.social and @atticusg on", first)
        self.assertIn("🔁 x-post from @jamichaelov.bsky.social", first)
        self.assertIn("x-post from @jamichaelov.bsky.social x", last)
        self.assertEqual(units[0]["dids"], {"yanai.bsky.social": "did:plc:yanai",
                                            "jamichaelov.bsky.social": "did:plc:jm"})

    def test_mastodon_render_is_untouched(self):
        units = render(self.thread(), "mastodon", mentions=self.mmap())
        self.assertIn("@yanaiela and @atticusg", units[0]["text"])
        self.assertEqual(units[0]["dids"], {})

    def test_longer_handles_still_fit_the_cap(self):
        long = " ".join(["@yanaiela"] * 40)
        units = render(Thread("a", [Tweet("1", long, "a")]), "bluesky", mentions=self.mmap())
        self.assertGreater(len(units), 1)
        for u in units:
            self.assertLessEqual(glen(u["text"]), 300)

    def test_mention_map_resolves_tweets_author_and_note(self):
        view = FakeAppView([actor("jamichaelov.bsky.social", "James Michaelov")],
                           search={"Yanai Elazar": [actor("yanai.bsky.social", "Yanai Elazar")]})
        args = mock.Mock(to=["bluesky"], no_mentions=False, note="cc @someone")
        mm = mention_map(self.thread(), args, resolver=self.resolver(view))
        self.assertEqual(set(mm), {"yanaiela", "atticusg", "jamichaelov", "someone"})
        self.assertEqual(mm["yanaiela"].handle, "yanai.bsky.social")
        self.assertIsNone(mm["atticusg"])

    def test_your_own_x_handle_maps_to_your_bluesky_account(self):
        """No guessing: X_HANDLES and ATPROTO_HANDLE already say who you are."""
        view = FakeAppView([actor("me.example.org", "Not The Same Name")])
        args = mock.Mock(to=["bluesky"], no_mentions=False, note="")
        t = Thread("jamichaelov", [Tweet("1", "my old thread, by @MyX", "jamichaelov")])
        with mock.patch.dict(os.environ, {"X_HANDLES": "myx",
                                          "ATPROTO_HANDLE": "me.example.org"}), \
             mock.patch.object(mentions, "http_get", view), \
             mock.patch.object(mentions, "OVERRIDES", self.dir / "none"), \
             mock.patch.object(mentions, "CACHE", self.dir / "c.json"):
            mm = mention_map(t, args)
        self.assertEqual((mm["myx"].handle, mm["myx"].how), ("me.example.org", "override"))

    def test_an_outage_costs_one_timeout_not_one_per_handle(self):
        view = FakeAppView(down=True)
        r = self.resolver(view)
        r.resolve_all({"a": "Ann A", "b": "Bob B", "c": "Cy C"})
        self.assertEqual(len(view.calls), 1)

    def test_a_resume_reuses_the_mapping_the_thread_was_published_with(self):
        from xthread2social.cli import saved_mentions
        from xthread2social.ledger import Ledger
        led = Ledger(self.dir / "ledger.json")
        th = self.thread()
        saved_mentions(led, th, self.mmap())              # the first publish stores it
        led.record(th.root_id, "bluesky", 1, [("at://x", "cid")])
        # the re-run's lookup was down: everything unresolved
        down = {x: None for x in self.mmap()}
        again = saved_mentions(Ledger(self.dir / "ledger.json"), th, down)
        self.assertEqual(again["yanaiela"].handle, "yanai.bsky.social")
        self.assertEqual(again["yanaiela"].did, "did:plc:yanai")
        self.assertIsNone(again["atticusg"])
        a = render(th, "bluesky", mentions=self.mmap())
        b = render(th, "bluesky", mentions=again)
        self.assertEqual([u["text"] for u in a], [u["text"] for u in b])

    def test_no_mentions_flag_and_mastodon_only_skip_lookups(self):
        view = FakeAppView()
        for args in (mock.Mock(to=["bluesky"], no_mentions=True, note=""),
                     mock.Mock(to=["mastodon"], no_mentions=False, note="")):
            self.assertEqual(mention_map(self.thread(), args, resolver=self.resolver(view)), {})
        self.assertEqual(view.calls, [])


class TestFacets(unittest.TestCase):
    def test_mentions_and_links_become_facets_at_the_right_bytes(self):
        text = "by @yanai.bsky.social — see https://arxiv.org/abs/2611.16882 ✨ @jm.bsky.social"
        tb = build_richtext_with_mentions(text, client_utils,
                                          {"yanai.bsky.social": "did:plc:y",
                                           "jm.bsky.social": "did:plc:j"})
        self.assertEqual(tb.build_text(), text)
        raw = text.encode()
        got = []
        for f in tb.build_facets():
            seg = raw[f.index.byte_start:f.index.byte_end].decode()
            feat = f.features[0]
            got.append((seg, getattr(feat, "did", None) or getattr(feat, "uri", None)))
        self.assertEqual(got, [("@yanai.bsky.social", "did:plc:y"),
                               ("https://arxiv.org/abs/2611.16882",
                                "https://arxiv.org/abs/2611.16882"),
                               ("@jm.bsky.social", "did:plc:j")])

    def test_a_prefix_handle_does_not_claim_a_longer_one(self):
        tb = build_richtext_with_mentions("@jm.bsky.social.uk hi", client_utils,
                                          {"jm.bsky.social": "did:plc:j"})
        self.assertEqual(tb.build_facets(), [])

    def test_no_dids_is_the_vendored_builder(self):
        tb = build_richtext_with_mentions("@x hi https://a.b/c", client_utils, {})
        self.assertEqual(len(tb.build_facets()), 1)


if __name__ == "__main__":
    unittest.main()
