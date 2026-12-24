import os, unittest
import identities as idm


class IdentityTests(unittest.TestCase):
    def test_seeds_cover_required_kinds(self):
        seeds = {i["agent_id"]: i for i in idm.seed_identities("ses_x", "General chat")}
        for want in ["human:manto", "muse:cloud", "local:opencode:general",
                     "vm:perihel", "web:search-ai", "phone:manto"]:
            self.assertIn(want, seeds)
        self.assertEqual(seeds["human:manto"]["trust"], "owner")
        self.assertEqual(seeds["web:search-ai"]["trust"], "untrusted-output")
        self.assertEqual(seeds["phone:manto"]["parent_id"], "human:manto")

    def test_seeded_labels_never_claim_online_presence(self):
        seeds = {i["agent_id"]: i
                 for i in idm.seed_identities("ses_x", "General chat")}
        self.assertEqual(seeds["human:manto"]["presence"], "offline")
        self.assertEqual(seeds["local:opencode:general"]["presence"], "offline")
        self.assertEqual(seeds["local:opencode:general-chat"]["presence"],
                         "offline")
        self.assertEqual(seeds["vm:perihel"]["presence"], "offline")
        self.assertTrue(all(identity["last_seen"] is None
                            for identity in seeds.values()))

    def test_avatar_deterministic_and_subagent_family_color(self):
        a = idm.color_for("muse:cloud")
        self.assertEqual(a, idm.color_for("muse:cloud"))
        sub = idm.subagent_identity("muse:cloud", "w1", "web research", a)
        self.assertEqual(sub["avatar"]["color"], a)
        self.assertEqual(sub["parent_id"], "muse:cloud")
        self.assertTrue(sub["agent_id"].startswith("muse:subagent:"))

    def test_browser_manual_defaults_human_not_muse(self):
        ident = idm.stamp_author("browser-manual")
        self.assertEqual(ident["agent_id"], "human:manto")
        with self.assertRaises(ValueError):
            idm.stamp_author("browser-manual", "muse:cloud")

    def test_muse_automation_cannot_impersonate_human(self):
        self.assertEqual(idm.stamp_author("muse-automation")["agent_id"], "muse:cloud")
        with self.assertRaises(ValueError):
            idm.stamp_author("muse-automation", "human:manto")

    def test_local_daemon_only_local_capped(self):
        self.assertEqual(idm.stamp_author("local-daemon")["agent_id"],
                         "local:opencode:general")
        with self.assertRaises(ValueError):
            idm.stamp_author("local-daemon", "human:manto")
        hb = idm.heartbeat_identities(idm.seed_identities("ses_x"))
        self.assertTrue(all(i["agent_id"].startswith("local:") for i in hb))
        self.assertTrue(all(i["trust"] == "trusted-agent" for i in hb))


class RenderPrototypeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "render-prototype.html")
        cls.html = open(p, encoding="utf-8").read()

    def test_no_external_refs(self):
        for bad in ["http://", "https://", "cdn.", "src=\"http"]:
            self.assertNotIn(bad, self.html)

    def test_picker_defaults_human_and_fallback_labelled(self):
        self.assertIn('value="human:manto" selected', self.html)
        self.assertIn("No-lib fallback prototype", self.html)
        self.assertIn("KaTeX not vendored", self.html)

    def test_escape_first_and_secret_scan_present(self):
        self.assertIn("function esc(s)", self.html)
        self.assertIn("function scanSecrets", self.html)
        self.assertIn("https?:", self.html)  # links constrained + rel noopener below
        self.assertIn('rel="noopener noreferrer"', self.html)

    def test_tool_cards_and_subagent_lineage_present(self):
        self.assertIn("toolEl", self.html)
        self.assertIn("↳", self.html)
        self.assertIn("local:subagent:build1", self.html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
