from pathlib import Path

import pytest

from sf_radar.filtering.prefilter import Prefilter

CONFIG = Path(__file__).resolve().parents[1] / "config" / "keywords.yaml"


@pytest.fixture(scope="module")
def pf() -> Prefilter:
    return Prefilter.from_yaml(CONFIG)


@pytest.mark.parametrize(
    "source,tier,title,body",
    [
        ("gn_help_retirements", 1, "B2C Commerce Customer Guide for Salesforce Authenticator (SFA) Deprecation", None),
        ("gn_sfben", 3, "Salesforce Connected Apps Are Being Replaced: What You Need to Do Now", None),
        ("gn_sfben", 3, "Salesforce's Latest Security Requirement Changes: How Admins Can Prepare", None),
        ("trust_messages", 1, "Security Advisory: Knit Connected Applications", "Salesforce has disabled..."),
        ("sf_blog", 2, "Salesforce Finally Confirms New Agent and MCP Pricing", None),
        # a body mentioning a "senior ... manager" must not count as a job posting
        ("sf_newsroom", 1, "Salesforce Gives AI Agents Their Own Identity", "said the senior product manager"),
    ],
)
def test_signal_passes(pf, source, tier, title, body):
    assert pf.score(source, tier, title, body).passed


@pytest.mark.parametrize(
    "source,tier,title",
    [
        ("gn_sf_retirements", 1, "Lead Software Engineer- Backend"),
        ("gn_help_retirements", 1, "Define a Field Set"),  # keyword only in a body we never saw
        ("gn_sfben", 3, "Why Salesforce's stock led the S&P 500's decliners"),
        ("sf_blog", 2, "How to Start an Agency"),
    ],
)
def test_noise_is_dropped(pf, source, tier, title):
    assert not pf.score(source, tier, title, None).passed


def test_each_rule_counts_once_and_is_reported(pf):
    v = pf.score("sf_blog", 2, "Workflow Rules retirement: retire and migrate", None)
    assert v.matched.count("retirement") == 1
    assert {"retirement", "migration"} <= set(v.matched)
