import sqlite3, unittest
from src.discovery import init_table, match_topics, normalize_url, upsert

TOPICS = [{"id": "bim_ifc", "enabled": True, "keywords": ["IFC", "clash detection"]},
          {"id": "off", "enabled": False, "keywords": ["IFC"]}]


class DiscoveryTests(unittest.TestCase):
    def test_normalize_url(self):
        a = normalize_url("https://www.GitHub.com/Foo/Bar.git/?utm_source=x#readme")
        b = normalize_url("https://github.com/foo/bar")
        self.assertEqual(a, b)

    def test_match_topics_only_enabled(self):
        self.assertEqual(match_topics("Tool for ifc models", TOPICS), ["bim_ifc"])
        self.assertEqual(match_topics("cooking blog", TOPICS), [])

    def test_upsert_dedup(self):
        con = sqlite3.connect(":memory:"); init_table(con)
        rec = {"kind": "web", "title": "t", "url": "https://example.com/a?utm_medium=m", "source": "s"}
        self.assertTrue(upsert(con, rec, "2026-11-30"))
        rec2 = dict(rec, url="https://www.example.com/a/")
        self.assertFalse(upsert(con, rec2, "2026-12-01"))
        row = con.execute("SELECT COUNT(*), MIN(first_seen), MAX(last_seen) FROM discoveries").fetchone()
        self.assertEqual(row, (1, "2026-11-30", "2026-12-01"))


if __name__ == "__main__":
    unittest.main()
