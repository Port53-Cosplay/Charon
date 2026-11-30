"""The harvest skips employers on the profile's blocked_employers list.

The cull already refuses postings from these employers on sight; the
harvest applies the same list one stage earlier so a blocked board is
never fetched, written, or paid for.
"""

from charon import gather
from charon.gather import (
    blocked_employer_names,
    blocked_employers_in,
    is_blocked_employer,
    list_employers,
)


REGISTRY = {
    "lever": [
        {"slug": "jobgether", "name": "Jobgether"},
        {"slug": "okta", "name": "Okta"},
    ],
    "smartrecruiters": [
        {"slug": "sgs", "name": "SGS"},
        {"slug": "cityofnewyork", "name": "City of New York"},
        {"slug": "nameless"},
    ],
}


class TestBlockedEmployerNames:
    def test_casefolds_trims_and_drops_junk(self):
        names = blocked_employer_names(
            {"blocked_employers": [" SGS ", "City of New York", 3, "", None]}
        )
        assert names == frozenset({"sgs", "city of new york"})

    def test_missing_key_is_empty(self):
        assert blocked_employer_names({}) == frozenset()
        assert blocked_employer_names({"blocked_employers": None}) == frozenset()

    def test_no_profile_file_means_no_blocking(self, tmp_path, monkeypatch):
        from charon import profile as profile_mod

        monkeypatch.setattr(profile_mod, "PROFILE_PATH", tmp_path / "absent.yaml")
        assert blocked_employer_names() == frozenset()
        # And it did not create one as a side effect.
        assert not (tmp_path / "absent.yaml").exists()

    def test_unreadable_profile_means_no_blocking(self, tmp_path, monkeypatch):
        from charon import profile as profile_mod

        bad = tmp_path / "profile.yaml"
        bad.write_text("- this is a list, not a mapping\n", encoding="utf-8")
        monkeypatch.setattr(profile_mod, "PROFILE_PATH", bad)
        assert blocked_employer_names() == frozenset()


class TestIsBlockedEmployer:
    def test_exact_case_insensitive_match_on_name(self):
        blocked = frozenset({"sgs"})
        assert is_blocked_employer({"slug": "x", "name": "sgs"}, blocked)
        assert is_blocked_employer({"slug": "x", "name": " SGS "}, blocked)
        assert not is_blocked_employer({"slug": "x", "name": "SGS Group"}, blocked)

    def test_falls_back_to_slug_without_name(self):
        assert is_blocked_employer({"slug": "nameless"}, frozenset({"nameless"}))

    def test_empty_blocklist_blocks_nothing(self):
        assert not is_blocked_employer({"slug": "x", "name": "SGS"}, frozenset())


class TestListEmployersBlocked:
    def test_explicit_blocklist_filters_pairs(self):
        blocked = frozenset({"jobgether", "sgs", "city of new york"})
        pairs = list_employers(REGISTRY, blocked=blocked)
        assert [e["slug"] for _, e in pairs] == ["okta", "nameless"]

    def test_empty_blocklist_disables_filter(self):
        pairs = list_employers(REGISTRY, blocked=frozenset())
        assert len(pairs) == 5

    def test_default_reads_profile(self, monkeypatch):
        monkeypatch.setattr(
            gather, "blocked_employer_names", lambda profile=None: frozenset({"okta"})
        )
        pairs = list_employers(REGISTRY)
        assert "okta" not in {e["slug"] for _, e in pairs}
        assert len(pairs) == 4

    def test_ats_filter_and_blocklist_compose(self):
        pairs = list_employers(REGISTRY, ats="smartrecruiters", blocked=frozenset({"sgs"}))
        assert [e["slug"] for _, e in pairs] == ["cityofnewyork", "nameless"]

    def test_blocked_employers_in_is_the_complement(self):
        blocked = frozenset({"jobgether", "sgs"})
        kept = {e["slug"] for _, e in list_employers(REGISTRY, blocked=blocked)}
        dropped = {e["slug"] for _, e in blocked_employers_in(REGISTRY, blocked=blocked)}
        assert dropped == {"jobgether", "sgs"}
        assert kept | dropped == {"jobgether", "okta", "sgs", "cityofnewyork", "nameless"}
        assert not (kept & dropped)


class TestGatherRegistrySkipsBlocked:
    def test_blocked_employer_is_never_fetched(self, monkeypatch):
        monkeypatch.setattr(gather, "load_registry", lambda: REGISTRY)
        monkeypatch.setattr(
            gather, "blocked_employer_names", lambda profile=None: frozenset({"jobgether", "sgs"})
        )
        monkeypatch.setattr(gather, "get_applied_companies", lambda: set())
        fetched: list[str] = []

        def fake_gather_employer(ats_name, entry, **kwargs):
            fetched.append(entry["slug"])
            return {
                "ats": ats_name, "slug": entry["slug"], "name": entry.get("name", ""),
                "fetched": 0, "new": 0, "dupes": 0, "skipped": 0, "error": None,
            }

        monkeypatch.setattr(gather, "gather_employer", fake_gather_employer)
        summaries = gather.gather_registry(workers=1, rate_limit_seconds=0)
        assert sorted(fetched) == ["cityofnewyork", "nameless", "okta"]
        assert len(summaries) == 3

    def test_explicit_blocked_slug_is_refused(self, monkeypatch):
        monkeypatch.setattr(gather, "load_registry", lambda: REGISTRY)
        monkeypatch.setattr(
            gather, "blocked_employer_names", lambda profile=None: frozenset({"sgs"})
        )
        monkeypatch.setattr(gather, "get_applied_companies", lambda: set())
        monkeypatch.setattr(
            gather, "gather_employer", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched"))
        )
        assert gather.gather_registry(slug="sgs", workers=1) == []
