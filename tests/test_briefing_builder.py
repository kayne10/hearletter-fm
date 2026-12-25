from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from briefing_fixtures import (
    FORWARDER,
    MORNING_BREW,
    RUNDOWN,
    TLDR,
    UNCONFIGURED,
    forwarded_email,
    sqs_record,
)
from hearletter_domain.briefing import BriefingConfig, StagedNewsletter
from hearletter_shared.config import REPO_CONFIG_PATH, load_briefing_config
from hearletter_shared.object_store import LocalObjectStore

NOW = datetime(2026, 10, 12, 14, 0, tzinfo=UTC)
SCRIPTS_PREFIX = "scripts/reader_example.com/2026-10-12/"


def script_keys(store: LocalObjectStore) -> list[str]:
    return [k for k in store.list_keys(SCRIPTS_PREFIX) if k.endswith("/script.json")]


def scripts(store: LocalObjectStore) -> list[dict[str, Any]]:
    """All of the day's scripts, oldest version first."""

    loaded = [json.loads(store.get_bytes(key)) for key in script_keys(store)]
    return sorted(loaded, key=lambda script: script.get("version", 0))


def only_script(store: LocalObjectStore) -> dict[str, Any]:
    (script,) = scripts(store)
    return script


def load_builder() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "services" / "briefing-builder" / "handler.py"
    spec = importlib.util.spec_from_file_location("briefing_builder_handler", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


builder = load_builder()


@pytest.fixture
def config() -> BriefingConfig:
    return load_briefing_config(REPO_CONFIG_PATH)


@pytest.fixture
def store(tmp_path: Path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "processed")


def run(
    emails: dict[str, bytes],
    *,
    store: LocalObjectStore,
    config: BriefingConfig,
    records: list[dict[str, Any]] | None = None,
) -> Any:
    records = records or [sqs_record(f"m-{key}", key) for key in emails]
    return builder.process_batch(
        records,
        read_raw=lambda ref: emails[ref.key],
        processed=store,
        config=config,
        now=NOW,
    )


def test_repo_config_has_the_three_morning_sources(config: BriefingConfig) -> None:
    assert [source.email for source in config.required_sources] == [
        "dan@tldrnewsletter.com",
        "crew@morningbrew.com",
        "news@daily.therundown.ai",
    ]
    assert config.required_source_count == 3


def test_one_batch_with_all_sources_builds_one_script(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    outcome = run({"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}, store=store, config=config)

    assert outcome.failed_message_ids == []
    assert len(outcome.staged) == 3
    assert [item["status"] for item in outcome.briefings] == ["built"]
    script = only_script(store)
    assert script["forwarder"] == FORWARDER
    assert script["title"] == "Morning Briefing - 2026-10-12"
    assert script["sources"] == [source.email for source in config.required_sources]
    text = script["text"]
    assert text.index("TLDR") < text.index("Morning Brew") < text.index("The Rundown")
    assert "Unsubscribe" not in text


def test_sources_split_across_batches_wait_then_build_once(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    first = run({"a": TLDR, "b": MORNING_BREW}, store=store, config=config)
    assert first.briefings[0]["status"] == "waiting"
    assert first.briefings[0]["missing"] == ["news@daily.therundown.ai"]
    assert script_keys(store) == []

    second = run({"c": RUNDOWN}, store=store, config=config)
    assert second.briefings[0]["status"] == "built"

    redelivered = run({"c": RUNDOWN}, store=store, config=config)
    assert redelivered.briefings[0]["status"] == "unchanged"
    assert len(script_keys(store)) == 1


def test_min_sources_allows_partial_briefing(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    outcome = run(
        {"a": TLDR, "b": MORNING_BREW},
        store=store,
        config=dataclasses.replace(config, min_sources=2),
    )
    assert outcome.briefings[0]["status"] == "built"


def test_unconfigured_source_is_ignored(store: LocalObjectStore, config: BriefingConfig) -> None:
    outcome = run({"x": UNCONFIGURED}, store=store, config=config)

    assert outcome.staged == [] and outcome.failed_message_ids == []
    reason = "unconfigured_source:Random News <hello@randomnews.com>"
    assert outcome.ignored == [{"key": "x", "reason": reason}]


def test_disallowed_forwarder_is_ignored(store: LocalObjectStore, config: BriefingConfig) -> None:
    restricted = dataclasses.replace(config, allowed_forwarders=("someone@else.com",))
    outcome = run({"a": TLDR}, store=store, config=restricted)

    assert outcome.staged == []
    assert outcome.ignored[0]["reason"] == f"forwarder_not_allowed:{FORWARDER}"


def test_ses_setup_and_s3_test_events_are_skipped(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    records = [
        {"messageId": "t", "body": json.dumps({"Event": "s3:TestEvent"})},
        sqs_record("s", "raw-email/default/AMAZON_SES_SETUP_NOTIFICATION"),
    ]
    outcome = run({}, store=store, config=config, records=records)
    assert outcome.staged == [] and outcome.failed_message_ids == []


def test_unreadable_email_fails_only_its_message(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    records = [sqs_record("good", "a"), sqs_record("bad", "missing")]
    outcome = run({"a": TLDR}, store=store, config=config, records=records)

    assert outcome.failed_message_ids == ["bad"]
    assert len(outcome.staged) == 1


def test_lost_conditional_write_reports_unchanged(
    store: LocalObjectStore, config: BriefingConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_put = store.put_bytes

    def racing_put(key: str, body: bytes, **kwargs: Any) -> bool:
        if key.endswith("/script.json"):  # another invocation wrote the script first
            original_put(key, b'{"other": true}', content_type="application/json")
        return original_put(key, body, **kwargs)

    monkeypatch.setattr(store, "put_bytes", racing_put)
    outcome = run({"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}, store=store, config=config)

    assert outcome.briefings[0]["status"] == "unchanged"
    assert only_script(store) == {"other": True}


def test_handler_returns_partial_batch_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    outcome = builder.BatchOutcome(failed_message_ids=["m-1"])
    monkeypatch.setattr(builder, "process_batch", lambda *args, **kwargs: outcome)
    monkeypatch.setenv("PROCESSED_BUCKET", "processed")
    monkeypatch.setattr(builder, "get_config", lambda: None)
    monkeypatch.setattr(builder, "get_conditions_fetcher", lambda: None)
    monkeypatch.setattr(builder, "get_settle_scheduler", lambda: None)

    assert builder.handler({"Records": []}, None) == {
        "batchItemFailures": [{"itemIdentifier": "m-1"}]
    }


def test_local_date_uses_configured_timezone() -> None:
    assert builder.local_date("2026-10-13T03:00:00Z", "America/Denver") == "2026-10-12"


class StubWriter:
    name = "claude-opus-5-5"

    def __init__(self, result: str | Exception) -> None:
        self.result = result
        self.calls = 0

    def write(self, **kwargs: Any) -> str:
        self.calls += 1
        self.last_kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def run_with_writer(store: LocalObjectStore, config: BriefingConfig, writer: StubWriter) -> Any:
    return builder.process_batch(
        [sqs_record(f"m-{k}", k) for k in ("a", "b", "c")],
        read_raw=lambda ref: {"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}[ref.key],
        processed=store,
        config=config,
        now=NOW,
        script_writer=writer,
    )


def test_ai_writer_text_is_used_and_template_kept(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    writer = StubWriter("Good morning. Today's big AI story is Anthropic.")
    outcome = run_with_writer(store, config, writer)

    script = only_script(store)
    assert outcome.briefings[0]["writer"] == "claude-opus-5-5"
    assert script["text"].startswith("Good morning. Today's big AI story")
    assert script["writer"] == "claude-opus-5-5"
    assert "Let's start with TLDR." in script["template_text"]


def test_ai_writer_failure_falls_back_to_template(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    outcome = run_with_writer(store, config, StubWriter(RuntimeError("API down")))

    script = only_script(store)
    assert outcome.failed_message_ids == []
    assert script["writer"] == "template" and script["template_text"] is None
    assert "Let's start with TLDR." in script["text"]


def test_ai_writer_not_called_while_waiting_or_after_built(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    writer = StubWriter("Good morning.")
    builder.process_batch(
        [sqs_record("m-a", "a")],
        read_raw=lambda ref: TLDR,
        processed=store,
        config=config,
        now=NOW,
        script_writer=writer,
    )
    assert writer.calls == 0
    run_with_writer(store, config, writer)
    run_with_writer(store, config, writer)
    assert writer.calls == 1


@pytest.mark.parametrize(
    ("sender_email", "sender_name"),
    [
        ("morningbrew@mail.sailthru.com", "Morning Brew"),  # alias (the 2026-10-14 miss)
        ("hello@news.morningbrew.com", "Brew Crew"),  # subdomain of a configured domain
        ("someone@unknown-esp.com", "Morning Brew"),  # display name only
    ],
)
def test_morning_brew_matches_alias_domain_or_name(
    store: LocalObjectStore, config: BriefingConfig, sender_email: str, sender_name: str
) -> None:
    brew = forwarded_email(
        source_email=sender_email,
        source_name=sender_name,
        subject="Character flaws",
        topics=["Starbucks", "Delta"],
    )
    outcome = run({"a": TLDR, "b": brew, "c": RUNDOWN}, store=store, config=config)

    assert outcome.ignored == []
    assert "inbox/reader_example.com/2026-10-12/crew_morningbrew.com.json" in outcome.staged
    assert outcome.briefings[0]["status"] == "built"


def test_shared_email_provider_domain_alone_does_not_match(config: BriefingConfig) -> None:
    assert config.source_for("othernews@mail.sailthru.com", "Other News") is None


def test_flush_builds_today_from_partial_sources(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    waiting = run({"a": TLDR, "c": RUNDOWN}, store=store, config=config)
    assert waiting.briefings[0]["status"] == "waiting"

    deadline = datetime(2026, 10, 12, 14, 0, tzinfo=UTC)  # 08:00 in America/Denver
    results = builder.flush_due_briefings(processed=store, config=config, now=deadline)

    assert len(results) == 1
    assert results[0]["status"] == "built" and results[0]["version"] == 1
    assert results[0]["script_key"] == script_keys(store)[0]
    script = only_script(store)
    assert script["sources"] == ["dan@tldrnewsletter.com", "news@daily.therundown.ai"]

    again = builder.flush_due_briefings(processed=store, config=config, now=deadline)
    assert again[0]["status"] == "unchanged"


def test_flush_ignores_other_days_and_empty_days(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"a": TLDR}, store=store, config=config)
    next_day = datetime(2026, 10, 13, 14, 0, tzinfo=UTC)

    assert builder.flush_due_briefings(processed=store, config=config, now=next_day) == []
    assert script_keys(store) == []


def test_handler_routes_flush_action(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        builder, "flush_due_briefings", lambda **kwargs: calls.append(kwargs) or ["ok"]
    )
    monkeypatch.setattr(builder, "get_config", lambda: None)
    monkeypatch.setattr(builder, "get_script_writer", lambda: None)
    monkeypatch.setattr(builder, "get_conditions_fetcher", lambda: None)
    monkeypatch.setenv("PROCESSED_BUCKET", "processed")

    assert builder.handler({"action": "flush"}, None) == {"briefings": ["ok"]}
    assert len(calls) == 1


def test_resending_the_same_emails_later_is_a_no_op(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    first = run({"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}, store=store, config=config)
    assert first.briefings[0]["status"] == "built"

    # Re-forwarded hours later: new raw email keys, identical newsletter content.
    resent = run({"x": TLDR, "y": MORNING_BREW, "z": RUNDOWN}, store=store, config=config)

    assert resent.briefings[0]["status"] == "unchanged"
    assert len(script_keys(store)) == 1


def test_late_newsletter_after_deadline_builds_version_two(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"a": TLDR, "c": RUNDOWN}, store=store, config=config)
    deadline = datetime(2026, 10, 12, 14, 0, tzinfo=UTC)
    builder.flush_due_briefings(processed=store, config=config, now=deadline)

    late = run({"b": MORNING_BREW}, store=store, config=config)

    assert late.briefings[0]["status"] == "built" and late.briefings[0]["version"] == 2
    first, second = scripts(store)
    assert first["title"] == "Morning Briefing - 2026-10-12"
    assert second["title"] == "Morning Briefing - 2026-10-12 (update 1)"
    assert len(second["sources"]) == 3
    assert first["episode_id"] != second["episode_id"]

    again = run({"b2": MORNING_BREW}, store=store, config=config)
    assert again.briefings[0]["status"] == "unchanged"
    assert len(script_keys(store)) == 2


def test_changed_newsletter_content_builds_a_new_version(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}, store=store, config=config)
    corrected = forwarded_email(
        source_email="dan@tldrnewsletter.com",
        source_name="TLDR",
        subject="TLDR 2026-10-12 (correction)",
        topics=["Nvidia", "Stripe"],
    )

    outcome = run({"d": corrected}, store=store, config=config)

    assert outcome.briefings[0]["status"] == "built"
    assert [script["version"] for script in scripts(store)] == [1, 2]


def test_tldr_and_rundown_use_their_template_parsers(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    fixtures = Path(__file__).parent / "fixtures"
    tldr = forwarded_email(
        source_email="dan@tldrnewsletter.com",
        source_name="TLDR",
        subject="TLDR 2026-10-20",
        topics=[],
        body=(fixtures / "tldr_2026-10-20.txt").read_text(),
    )
    rundown = forwarded_email(
        source_email="news@daily.therundown.ai",
        source_name="The Rundown",
        subject="The Rundown",
        topics=[],
        body=(fixtures / "rundown_2026-10-20.txt").read_text(),
    )
    run({"t": tldr, "r": rundown, "b": MORNING_BREW}, store=store, config=config)

    staged = {
        item["source_name"]: item
        for item in (json.loads(store.get_bytes(key)) for key in store.list_keys("inbox/"))
    }
    assert staged["TLDR"]["extractor"] == "tldr"
    assert staged["The Rundown"]["extractor"] == "rundown"
    assert staged["Morning Brew"]["extractor"] == "generic"
    assert [s["title"] for s in staged["The Rundown"]["stories"]][1] == (
        "One hacker’s AI agents break into 100+ companies"
    )
    assert len(staged["TLDR"]["stories"]) == config.stories_to_stage


def test_parser_that_finds_nothing_falls_back_to_generic(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"a": TLDR}, store=store, config=config)  # synthetic TLDR without TLDR's layout

    (key,) = store.list_keys("inbox/")
    staged = json.loads(store.get_bytes(key))
    assert staged["extractor"] == "generic"
    assert staged["stories"]


# --- Optional (weekly) sources ---------------------------------------------------------------

DEW_EMAIL = "dataengineeringweekly@substack.com"
DEW_STAGED_KEY = "inbox/reader_example.com/2026-10-12/dataengineeringweekly_substack.com.json"
DEW_BODY = (Path(__file__).parent / "fixtures" / "dew_2026-10-25.txt").read_text()


def at(day: int, time: str = "07:15") -> str:
    """Email Date header for October <day> 2026 at <time> Denver time (Oct 12 is a Monday)."""

    weekday = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][(day - 12) % 7]
    return f"{weekday}, {day} Oct 2026 {time}:00 -0600"


def dew(sent: str, subject: str = "Data Engineering Weekly #293") -> bytes:
    return forwarded_email(
        source_email=DEW_EMAIL,
        source_name="Ananth Packkildurai from Data Engineering Weekly",
        subject=subject,
        topics=[],
        body=DEW_BODY,
        date=sent,
    )


def dailies(sent: str, tag: str) -> dict[str, bytes]:
    """The three required newsletters for one morning; tag makes each day's content differ."""

    sources = [
        ("dan@tldrnewsletter.com", "TLDR"),
        ("crew@morningbrew.com", "Morning Brew"),
        ("news@daily.therundown.ai", "The Rundown"),
    ]
    return {
        f"{tag}-{name}": forwarded_email(
            source_email=email,
            source_name=name,
            subject=f"{name} {tag}",
            topics=[f"{name}{tag}corp", f"{name}{tag}labs"],
            date=sent,
        )
        for email, name in sources
    }


def day_script_list(store: LocalObjectStore, day: str) -> list[dict[str, Any]]:
    keys = [
        k
        for k in store.list_keys(f"scripts/reader_example.com/{day}/")
        if k.endswith("script.json")
    ]
    return sorted((json.loads(store.get_bytes(k)) for k in keys), key=lambda s: s["version"])


def test_weekly_arriving_before_the_episode_joins_it(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    outcome = run({"w": dew(at(12, "06:00")), **dailies(at(12), "mon")}, store=store, config=config)

    assert outcome.briefings[0]["status"] == "built"
    assert outcome.briefings[0]["optional"] == [DEW_EMAIL]
    (script,) = day_script_list(store, "2026-10-12")
    assert DEW_EMAIL in script["sources"]
    staged = json.loads(
        store.get_bytes(
            "inbox/reader_example.com/2026-10-12/dataengineeringweekly_substack.com.json"
        )
    )
    assert staged["extractor"] == "divider" and len(staged["stories"]) == 2  # max_stories


def test_weekly_alone_never_triggers_an_episode(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    outcome = run({"w": dew(at(12))}, store=store, config=config)

    assert outcome.briefings[0]["status"] == "waiting"
    assert outcome.briefings[0]["missing"] == [s.email for s in config.required_sources]
    assert day_script_list(store, "2026-10-12") == []


def test_manual_flush_can_build_from_the_weekly_alone(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"w": dew(at(12))}, store=store, config=config)

    (result,) = builder.flush_due_briefings(
        processed=store, config=config, now=datetime(2026, 10, 12, 18, 0, tzinfo=UTC)
    )

    assert result["status"] == "built" and result["optional"] == [DEW_EMAIL]


def test_weekly_after_the_episode_waits_for_tomorrow_and_is_used_once(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run(dailies(at(12), "mon"), store=store, config=config)

    late = run({"w": dew(at(12, "20:00"))}, store=store, config=config)
    assert late.briefings[0]["status"] == "unchanged"  # no "(update 1)" email for the weekly
    assert len(day_script_list(store, "2026-10-12")) == 1

    tuesday = run(dailies(at(13), "tue"), store=store, config=config)
    assert tuesday.briefings[0]["optional"] == [DEW_EMAIL]

    wednesday = run(dailies(at(14), "wed"), store=store, config=config)
    assert wednesday.briefings[0]["status"] == "built"
    assert wednesday.briefings[0]["optional"] == []  # already played on Tuesday


def test_weekly_expires_after_its_carry_over_window(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"w": dew(at(12))}, store=store, config=config)  # Monday, no dailies that day

    eight_days_later = run(dailies(at(20), "next-tue"), store=store, config=config)

    assert eight_days_later.briefings[0]["status"] == "built"
    assert eight_days_later.briefings[0]["optional"] == []


def test_update_for_a_late_daily_keeps_the_weekly_it_already_had(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    run({"w": dew(at(12, "06:00")), **dailies(at(12), "mon")}, store=store, config=config)
    corrected = forwarded_email(
        source_email="dan@tldrnewsletter.com",
        source_name="TLDR",
        subject="TLDR correction",
        topics=["Correctioncorp", "Fixlabs"],
        date=at(12, "09:00"),
    )

    update = run({"fix": corrected}, store=store, config=config)

    assert update.briefings[0]["status"] == "built" and update.briefings[0]["version"] == 2
    assert update.briefings[0]["optional"] == [DEW_EMAIL]
    staged_dew = StagedNewsletter.from_dict(json.loads(store.get_bytes(DEW_STAGED_KEY)))
    first, second = day_script_list(store, "2026-10-12")
    assert staged_dew.content_digest() in first["included_digests"]
    assert staged_dew.content_digest() in second["included_digests"]


class StubFetcher:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.dates: list[str] = []

    def __call__(self, episode_date: str) -> Any:
        self.dates.append(episode_date)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def run_with_fetcher(
    store: LocalObjectStore,
    config: BriefingConfig,
    writer: StubWriter | None,
    fetcher: StubFetcher,
) -> Any:
    return builder.process_batch(
        [sqs_record(f"m-{k}", k) for k in ("a", "b", "c")],
        read_raw=lambda ref: {"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}[ref.key],
        processed=store,
        config=config,
        now=NOW,
        script_writer=writer,
        conditions_fetcher=fetcher,
    )


def test_local_conditions_are_fetched_once_for_the_episode_date(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    conditions = SimpleNamespace(to_prompt_dict=lambda: {"weather": "snowy"})
    writer = StubWriter("Good morning. Fresh snow at Winter Park.")
    fetcher = StubFetcher(conditions)

    run_with_fetcher(store, config, writer, fetcher)
    run_with_fetcher(store, config, writer, fetcher)  # redelivery: unchanged, no refetch

    assert fetcher.dates == ["2026-10-12"]
    assert writer.last_kwargs["local_conditions"] is conditions


def test_local_conditions_failure_still_builds_ai_script(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    writer = StubWriter("Good morning. Today's big AI story is Anthropic.")

    outcome = run_with_fetcher(store, config, writer, StubFetcher(TimeoutError("slow")))

    assert outcome.failed_message_ids == []
    assert only_script(store)["writer"] == "claude-opus-5-5"
    assert writer.last_kwargs["local_conditions"] is None


def test_template_mode_never_fetches_conditions(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    fetcher = StubFetcher(SimpleNamespace(to_prompt_dict=dict))

    run_with_fetcher(store, config, None, fetcher)

    assert fetcher.dates == []
    assert only_script(store)["writer"] == "template"


def test_conditions_fetcher_follows_config(config: BriefingConfig) -> None:
    assert builder.build_conditions_fetcher(config) is not None
    assert (
        builder.build_conditions_fetcher(dataclasses.replace(config, local_conditions=None)) is None
    )


# --- Settle: build after the forwarding burst goes quiet --------------------------------------


class SettleQueue:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    def __call__(self, request: Any) -> None:
        self.requests.append(request)

    def records(self) -> list[dict[str, Any]]:
        return [
            {"messageId": f"settle-{index}", "body": request.to_body()}
            for index, request in enumerate(self.requests)
        ]


def forward(
    emails: dict[str, bytes],
    *,
    store: LocalObjectStore,
    config: BriefingConfig,
    queue: SettleQueue,
) -> Any:
    return builder.process_batch(
        [sqs_record(f"m-{key}", key) for key in emails],
        read_raw=lambda ref: emails[ref.key],
        processed=store,
        config=config,
        now=NOW,
        schedule_settle=queue,
    )


def settle(store: LocalObjectStore, config: BriefingConfig, records: list[dict[str, Any]]) -> Any:
    return builder.process_settle_records(records, processed=store, config=config, now=NOW)


def test_settle_builds_a_short_day_after_the_burst(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    queue = SettleQueue()

    outcome = forward({"a": TLDR, "b": MORNING_BREW}, store=store, config=config, queue=queue)

    assert outcome.briefings[0]["status"] == "waiting"
    (request,) = queue.requests
    assert (request.episode_date, request.staged_count) == ("2026-10-12", 2)

    settled = settle(store, config, queue.records())

    assert settled.failed_message_ids == []
    assert settled.briefings[0]["status"] == "built"
    assert only_script(store)["sources"] == ["dan@tldrnewsletter.com", "crew@morningbrew.com"]


def test_older_settle_check_is_superseded_by_a_later_forward(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    queue = SettleQueue()
    forward({"a": TLDR}, store=store, config=config, queue=queue)
    forward({"b": MORNING_BREW}, store=store, config=config, queue=queue)
    first, second = queue.records()

    assert settle(store, config, [first]).briefings[0]["status"] == "superseded"
    assert script_keys(store) == []
    assert settle(store, config, [second]).briefings[0]["status"] == "built"


def test_full_burst_builds_immediately_without_a_settle_check(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    queue = SettleQueue()

    forward({"a": TLDR, "b": MORNING_BREW, "c": RUNDOWN}, store=store, config=config, queue=queue)

    assert queue.requests == []
    assert len(script_keys(store)) == 1


def test_late_settle_check_after_full_build_changes_nothing(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    queue = SettleQueue()
    forward({"a": TLDR, "b": MORNING_BREW}, store=store, config=config, queue=queue)
    stale = queue.records()
    forward({"c": RUNDOWN}, store=store, config=config, queue=queue)  # completes the day

    assert settle(store, config, stale).briefings[0]["status"] == "superseded"
    assert len(script_keys(store)) == 1


def test_duplicate_settle_checks_build_once(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    queue = SettleQueue()
    forward({"a": TLDR}, store=store, config=config, queue=queue)
    forward({"a": TLDR}, store=store, config=config, queue=queue)  # re-forward, same count

    results = settle(store, config, queue.records())

    assert [item["status"] for item in results.briefings] == ["built", "unchanged"]
    assert len(script_keys(store)) == 1


def test_weekly_alone_is_left_to_carry_over(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    queue = SettleQueue()
    forward({"w": dew(at(12, "05:50"))}, store=store, config=config, queue=queue)

    settled = settle(store, config, queue.records())

    assert settled.briefings[0]["status"] == "waiting_for_required"
    assert script_keys(store) == []


def test_malformed_settle_message_fails_for_redelivery(
    store: LocalObjectStore, config: BriefingConfig
) -> None:
    bad = {"messageId": "bad", "body": json.dumps({"action": "settle", "forwarder": "x"})}

    assert settle(store, config, [bad]).failed_message_ids == ["bad"]


def test_settle_scheduler_sends_a_delayed_message() -> None:
    sent: list[dict[str, Any]] = []
    sqs = SimpleNamespace(send_message=lambda **kwargs: sent.append(kwargs))
    schedule = builder.build_settle_scheduler(sqs_client=sqs, queue_url="q", delay_seconds=180)

    schedule(builder.SettleRequest("reader@example.com", "2026-10-12", 2))

    (message,) = sent
    assert message["DelaySeconds"] == 180 and message["QueueUrl"] == "q"
    assert builder.SettleRequest.from_body(message["MessageBody"]).staged_count == 2


def test_handler_routes_settle_records(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[dict[str, Any]]] = []

    def fake_settle(records: list[dict[str, Any]], **kwargs: Any) -> Any:
        calls.append(records)
        return builder.BatchOutcome(failed_message_ids=["s-1"])

    monkeypatch.setattr(builder, "process_settle_records", fake_settle)
    monkeypatch.setattr(builder, "process_batch", lambda *a, **k: pytest.fail("not an email"))
    monkeypatch.setattr(builder, "get_config", lambda: None)
    monkeypatch.setattr(builder, "get_script_writer", lambda: None)
    monkeypatch.setattr(builder, "get_conditions_fetcher", lambda: None)
    monkeypatch.setenv("PROCESSED_BUCKET", "processed")
    record = {
        "messageId": "s-1",
        "body": builder.SettleRequest("r@x.com", "2026-10-12", 1).to_body(),
    }

    result = builder.handler({"Records": [record]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "s-1"}]}
    assert calls == [[record]]


@pytest.mark.parametrize("morning_sources", [3, 2])  # full burst, and a day missing The Rundown
def test_weekly_forwarded_the_night_before_joins_next_mornings_episode(
    store: LocalObjectStore, config: BriefingConfig, morning_sources: int
) -> None:
    queue = SettleQueue()
    forward({"w": dew(at(11, "22:50"))}, store=store, config=config, queue=queue)
    night = settle(store, config, queue.records())
    assert night.briefings[0]["status"] == "waiting_for_required"
    assert day_script_list(store, "2026-10-11") == []

    morning = dict(list(dailies(at(12), "mon").items())[:morning_sources])
    queue = SettleQueue()
    forward(morning, store=store, config=config, queue=queue)
    settle(store, config, queue.records())

    (script,) = day_script_list(store, "2026-10-12")
    assert DEW_EMAIL in script["sources"]
    assert len(script["sources"]) == morning_sources + 1
