"""Unit tests for the pure decision logic (no network / no credentials needed)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from preflight import (  # noqa: E402
    MIN_PORTRAIT_45,
    MIN_SQUARE,
    MIN_VERTICAL,
    classify_ratio,
    coverage_gaps,
    excluded_placements,
    expand_placements,
)


class TestClassifyRatio:
    def test_square(self):
        assert classify_ratio(1080, 1080) == ("square(1:1)", MIN_SQUARE)

    def test_vertical(self):
        assert classify_ratio(1080, 1920) == ("vertical(9:16)", MIN_VERTICAL)

    def test_portrait_45(self):
        assert classify_ratio(1080, 1350) == ("portrait(4:5)", MIN_PORTRAIT_45)

    def test_near_square_within_tolerance(self):
        # 5% tolerance: 1080x1040 (r=1.038) still counts as square.
        assert classify_ratio(1080, 1040)[0] == "square(1:1)"

    def test_other_ratio_has_no_minimum(self):
        label, minsize = classify_ratio(1200, 628)  # classic 1.91:1 link image
        assert label.startswith("other(")
        assert minsize is None

    def test_missing_dimensions(self):
        assert classify_ratio(0, 0) == ("unknown", None)
        assert classify_ratio(None, 1080) == ("unknown", None)


class TestExpandPlacements:
    def test_facebook_and_instagram(self):
        spec = {
            "publisher_platforms": ["facebook", "instagram"],
            "facebook_positions": ["feed", "story"],
            "instagram_positions": ["stream", "reels"],
        }
        assert expand_placements(spec) == {
            ("facebook", "feed"),
            ("facebook", "story"),
            ("instagram", "stream"),
            ("instagram", "reels"),
        }

    def test_platform_without_positions_yields_nothing(self):
        # instagram enabled but no instagram_positions -> nothing expands for it.
        spec = {"publisher_platforms": ["instagram"], "facebook_positions": ["feed"]}
        assert expand_placements(spec) == set()

    def test_excluded_platform_becomes_pseudo_placement(self):
        spec = {"publisher_platforms": ["facebook", "audience_network"], "facebook_positions": ["feed"]}
        assert ("audience_network", "*") in expand_placements(spec)

    def test_empty_spec(self):
        assert expand_placements({}) == set()


class TestExcludedPlacements:
    def test_dead_facebook_position_flagged(self):
        assert excluded_placements({("facebook", "instream_video")}) == [
            "excluded placement enabled: facebook/instream_video"
        ]

    def test_excluded_platform_flagged(self):
        assert excluded_placements({("threads", "*")}) == ["excluded platform enabled: threads"]

    def test_clean_placements_pass(self):
        assert excluded_placements({("facebook", "feed"), ("instagram", "reels")}) == []


class TestCoverageGaps:
    def test_gap_detected(self):
        enabled = {("facebook", "feed"), ("instagram", "reels")}
        covered = {("facebook", "feed")}
        assert coverage_gaps(enabled, covered) == {("instagram", "reels")}

    def test_fully_covered(self):
        placements = {("facebook", "feed"), ("instagram", "story")}
        assert coverage_gaps(placements, placements) == set()

    def test_dead_platforms_excluded_from_gap_math(self):
        # audience_network is a separate violation; it must not count as a coverage gap.
        enabled = {("facebook", "feed"), ("audience_network", "*")}
        covered = {("facebook", "feed")}
        assert coverage_gaps(enabled, covered) == set()
