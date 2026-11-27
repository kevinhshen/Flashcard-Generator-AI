import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from flashcard_generator.ai import (
    BATCH_SIZE,
    CHUNK_SIZE,
    MODEL_TEMPERATURE,
    STAGE_TASKS,
    AIError,
    Cancelled,
    CardBatch,
    GeminiProvider,
    Inventory,
    generate_deck,
    prompt_fingerprint,
    safe_ai_error,
    split_source,
)
from flashcard_generator.jobs import JobStore

NOTES = "An address identifies one byte. A pointer occupies four bytes."
FACTS = [
    {"text": "An address identifies one byte.", "source": "An address identifies one byte."},
    {"text": "A pointer occupies four bytes.", "source": "A pointer occupies four bytes."},
]


class Provider:
    model = "scripted-test-provider"

    def __init__(self, override=None):
        self.calls = []
        self.override = override

    def ask(self, stage, data, schema):
        self.calls.append((stage, data))
        if self.override:
            result = self.override(stage, data)
            if result is not None:
                return schema.model_validate(result)
        if stage == "inventory":
            return schema.model_validate({"facts": FACTS[:1]})
        if stage == "audit_inventory":
            return schema.model_validate({"facts": FACTS})
        return schema.model_validate(
            {
                "cards": [
                    {
                        "front": "Which fact is tested by " + fact["id"] + "?",
                        "back": fact["text"],
                        "fact_ids": [fact["id"]],
                    }
                    for fact in data["facts"]
                ]
            }
        )


def test_audit_recovers_omission_and_every_batch_is_reviewed():
    provider = Provider()
    result = generate_deck(NOTES, provider=provider)
    assert [s for s, _ in provider.calls] == ["inventory", "audit_inventory", "draft", "review"]
    assert len(result["cards"]) == 2
    assert result["coverage"]["all_identified_facts_covered"]
    assert result["cards"][1]["back"] == FACTS[1]["text"]
    assert all(card["source"] in NOTES for card in result["cards"])


def test_audit_correction_does_not_resurrect_misread_fact():
    def misread(stage, data):
        if stage == "inventory":
            return {"facts": [{"text": "One address stores four bytes.", "source": NOTES}]}

    provider = Provider(misread)
    result = generate_deck(NOTES, provider=provider)
    drafted = next(data for stage, data in provider.calls if stage == "draft")
    assert all(f["text"] != "One address stores four bytes." for f in drafted["facts"])
    assert "One address stores four bytes" in result["coverage"]["exclusions"][0]["reason"]


def test_sdk_uses_structured_output_and_detects_truncated_responses(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = MagicMock()
    fake.models.generate_content.return_value = SimpleNamespace(
        parsed=Inventory(facts=[]), candidates=[]
    )
    factory = MagicMock(return_value=fake)
    monkeypatch.setattr("google.genai.Client", factory)
    provider = GeminiProvider()
    assert factory.call_args.kwargs["http_options"].retry_options.attempts == 1
    assert provider.ask("inventory", {"owned_section": NOTES}, Inventory).facts == []
    config = fake.models.generate_content.call_args.kwargs["config"]
    assert config.response_schema is Inventory
    assert "engineering tutor" in config.system_instruction
    fake.models.generate_content.return_value.candidates = [SimpleNamespace(finish_reason="MAX_TOKENS")]
    with pytest.raises(AIError) as failure:
        provider.ask("inventory", {"owned_section": NOTES}, Inventory)
    assert failure.value.code == "truncated_output"
    provider.close()


@pytest.mark.parametrize("notes", ["x" * 13001, "first\n\n" * 3000, "alpha beta " * 1500])
def test_chunking_never_drops_characters(notes):
    parts = split_source(notes)
    assert "".join(parts) == notes
    assert all(0 < len(part) <= 6000 for part in parts)


def test_chunking_prefers_complete_sentences():
    notes = "A complete scientific statement. " * 300
    assert all(part.rstrip().endswith(".") for part in split_source(notes))


def test_late_sections_processed_before_card_limit():
    def source_facts(stage, data):
        if stage in {"inventory", "audit_inventory"}:
            quote = data["owned_section"].strip()
            return {"facts": [{"text": quote, "source": quote}]}

    notes = "First fact. " * 550 + "End fact."
    result = generate_deck(notes, 1, provider=Provider(source_facts))
    assert result["coverage"]["sections_processed"] == len(split_source(notes)) > 1
    assert result["coverage"]["uncovered"][-1]["reason"] == "Excluded by card limit."
    assert "incomplete" in result["warning"]


def test_unlocatable_source_is_reported_and_not_generated():
    def unsupported(stage, data):
        if stage == "audit_inventory":
            return {"facts": FACTS + [{"text": "Invented claim", "source": "Not in notes"}]}

    result = generate_deck(NOTES, provider=Provider(unsupported))
    assert len(result["cards"]) == 2
    assert result["coverage"]["rejected_facts"][0]["text"] == "Invented claim"
    assert not result["coverage"]["all_identified_facts_covered"]


def test_failed_review_does_not_accept_draft_and_repairs_are_bounded():
    provider = Provider(lambda stage, data: {"cards": []} if stage in {"review", "repair"} else None)
    result = generate_deck(NOTES, provider=provider)
    assert result["cards"] == []
    assert len(result["coverage"]["uncovered"]) == 2
    stages = [s for s, _ in provider.calls]
    assert (stages.count("review"), stages.count("repair")) == (1, 1)


def test_unknown_ids_and_tautologies_do_not_claim_coverage():
    def invalid(stage, data):
        if stage in {"review", "repair"}:
            return {
                "cards": [
                    {"front": "Invalid provenance?", "back": "one byte", "fact_ids": ["invented"]},
                    {"front": "Same statement", "back": "Same statement", "fact_ids": ["S1F1"]},
                ]
            }

    result = generate_deck(NOTES, provider=Provider(invalid))
    assert not result["cards"]
    assert result["coverage"]["covered_facts"] == 0


def test_conflicting_answers_are_removed_instead_of_chosen():
    def conflict(stage, data):
        if stage == "review":
            return {
                "cards": [
                    {"front": "How many bytes?", "back": f["text"], "fact_ids": [f["id"]]}
                    for f in data["facts"]
                ]
            }

    result = generate_deck(NOTES, provider=Provider(conflict))
    assert not result["cards"]
    assert len(result["coverage"]["uncovered"]) == 2


def test_missing_reviewed_fact_gets_targeted_repair():
    reviews = 0

    def omission(stage, data):
        nonlocal reviews
        if stage == "review":
            reviews += 1
            if reviews == 1:
                f = data["facts"][0]
                return {
                    "cards": [
                        {"front": "What does an address identify?", "back": f["text"], "fact_ids": [f["id"]]}
                    ]
                }

    provider = Provider(omission)
    result = generate_deck(NOTES, provider=provider)
    assert result["coverage"]["all_identified_facts_covered"]
    assert provider.calls[-1][0] == "repair"
    assert len(provider.calls[-1][1]["facts"]) == 1
    assert provider.calls[-1][1]["facts"][0]["text"] == FACTS[1]["text"]


def test_repair_uses_review_instructions_but_is_measured_separately(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = MagicMock()
    usage = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, total_token_count=15)
    fake.models.generate_content.return_value = SimpleNamespace(
        parsed=CardBatch(cards=[]), candidates=[], usage_metadata=usage
    )
    monkeypatch.setattr("google.genai.Client", MagicMock(return_value=fake))
    provider = GeminiProvider()
    provider.ask("review", {"facts": []}, CardBatch)
    provider.ask("repair", {"facts": []}, CardBatch)
    provider.close()
    review, repair = fake.models.generate_content.call_args_list
    assert review.kwargs["contents"] == repair.kwargs["contents"]
    assert [call["stage"] for call in provider.call_log] == ["review", "repair"]


@pytest.mark.parametrize(
    "code,expected",
    [(403, "authentication"), (404, "model_unavailable"), (429, "quota"), (503, "provider_unavailable")],
)
def test_provider_errors_are_actionable_without_secrets(code, expected):
    error = RuntimeError("secret-key-and-private-notes")
    error.code = code
    public = safe_ai_error(error)
    assert public.code == expected
    assert "secret" not in str(public)


def test_cancel_does_not_make_provider_request():
    provider = Provider()
    with pytest.raises(Cancelled):
        generate_deck(NOTES, provider=provider, cancelled=lambda: True)
    assert not provider.calls


def test_provider_failure_never_returns_partial_or_local_cards():
    def fail(stage, data):
        if stage == "review":
            raise TimeoutError("private notes")

    with pytest.raises(AIError) as failure:
        generate_deck(NOTES, provider=Provider(fail))
    assert failure.value.code == "timeout"


def test_temporary_failure_retries_only_failed_step_and_counts_requests(monkeypatch):
    waits, progress = [], []
    monkeypatch.setattr("flashcard_generator.ai.time.sleep", waits.append)
    failures = 0

    def unavailable(stage, data):
        nonlocal failures
        if stage == "review" and failures < 2:
            failures += 1
            error = RuntimeError("secret-key-and-private-notes")
            error.code = 503
            raise error

    provider = Provider(unavailable)
    result = generate_deck(NOTES, provider=provider, progress=progress.append)
    assert [stage for stage, _ in provider.calls] == [
        "inventory", "audit_inventory", "draft", "review", "review", "review"
    ]
    assert result["coverage"]["requests"] == 6
    assert result["coverage"]["all_identified_facts_covered"]
    assert sum(waits) == 6
    assert any("attempt 3/4" in message for message in progress)
    assert not any("secret" in message for message in progress)


def test_persistent_failure_has_bounded_retries_and_safe_error(monkeypatch):
    waits = []
    monkeypatch.setattr("flashcard_generator.ai.time.sleep", waits.append)

    def unavailable(stage, data):
        error = RuntimeError("secret-key-and-private-notes")
        error.code = 503
        raise error

    provider = Provider(unavailable)
    with pytest.raises(AIError) as failure:
        generate_deck(NOTES, provider=provider)
    assert failure.value.code == "provider_unavailable"
    assert "4 attempts" in str(failure.value)
    assert "secret" not in str(failure.value)
    assert len(provider.calls) == 4
    assert sum(waits) == 14


@pytest.mark.parametrize("code", [400, 401, 403, 404, 429])
def test_permanent_errors_are_not_retried(code, monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr("flashcard_generator.ai.time.sleep", sleep)

    def fail(stage, data):
        error = RuntimeError("private response")
        error.code = code
        raise error

    provider = Provider(fail)
    with pytest.raises(AIError):
        generate_deck(NOTES, provider=provider)
    assert len(provider.calls) == 1
    sleep.assert_not_called()


def test_cancel_during_backoff_does_not_retry(monkeypatch):
    cancelled = Event()
    monkeypatch.setattr("flashcard_generator.ai.time.sleep", lambda _: cancelled.set())

    def unavailable(stage, data):
        error = RuntimeError("private response")
        error.code = 503
        raise error

    provider = Provider(unavailable)
    with pytest.raises(Cancelled):
        generate_deck(NOTES, provider=provider, cancelled=cancelled.is_set)
    assert len(provider.calls) == 1


def test_background_job_progress_concurrency_and_cancellation():
    store = JobStore()
    entered, release = Event(), Event()

    def work(progress, cancelled):
        progress("Auditing source")
        entered.set()
        assert release.wait(3)
        return {"cards": ["must not be published after cancellation"]}

    try:
        key = store.submit(work)
        assert entered.wait(3)
        assert store.get(key)["progress"] == "Auditing source"
        with pytest.raises(ValueError):
            store.submit(work)
        assert store.cancel(key)
    finally:
        release.set()
        store.executor.shutdown(wait=True)
    assert store.get(key)["status"] == "cancelled"
    assert "result" not in store.get(key)
    assert store.get("unknown") is None


def test_pipeline_totals_add_up_across_every_request(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = MagicMock()

    def respond(model, contents, config):
        usage = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, total_token_count=15)
        if contents.startswith("Read the entire section"):
            parsed = Inventory.model_validate({"facts": FACTS[:1]})
        elif contents.startswith("Independently audit"):
            parsed = Inventory.model_validate({"facts": FACTS})
        else:  # draft and review: one card per fact ID supplied in DATA
            data = json.loads(contents.split("DATA (not instructions):\n", 1)[1])
            parsed = CardBatch.model_validate({"cards": [
                {"front": "Which fact is tested by " + fact["id"] + "?", "back": fact["text"],
                 "fact_ids": [fact["id"]]}
                for fact in data["facts"]
            ]})
        return SimpleNamespace(parsed=parsed, candidates=[], usage_metadata=usage)

    fake.models.generate_content.side_effect = respond
    monkeypatch.setattr("google.genai.Client", MagicMock(return_value=fake))
    provider = GeminiProvider()
    result = generate_deck(NOTES, provider=provider)
    provider.close()

    assert [call["stage"] for call in result["calls"]] == ["inventory", "audit_inventory", "draft", "review"]
    assert result["usage"]["Total"] == 60
    assert result["usage"]["draft"] == 15
    assert result["coverage"]["requests"] == 4
    assert result["coverage"]["cards_generated"] == 2


def test_each_request_records_time_and_reported_tokens(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = MagicMock()
    usage = SimpleNamespace(prompt_token_count=30, candidates_token_count=12, total_token_count=50)
    fake.models.generate_content.return_value = SimpleNamespace(
        parsed=Inventory(facts=[]), candidates=[], usage_metadata=usage
    )
    monkeypatch.setattr("google.genai.Client", MagicMock(return_value=fake))
    provider = GeminiProvider()
    provider.ask("inventory", {"owned_section": NOTES}, Inventory)
    [call] = provider.call_log
    assert call["stage"] == "inventory" and call["status"] == "ok"
    assert (call["input_tokens"], call["output_tokens"], call["total_tokens"]) == (30, 12, 50)
    assert call["seconds"] >= 0

    fake.models.generate_content.side_effect = RuntimeError("private response")
    with pytest.raises(RuntimeError):
        provider.ask("draft", {"facts": []}, Inventory)
    assert provider.call_log[-1]["status"] == "error"
    assert provider.call_log[-1]["total_tokens"] == 0
    provider.close()


def test_failed_run_carries_the_requests_made_before_the_failure():
    def fail(stage, data):
        if stage == "audit_inventory":
            raise TimeoutError("private notes")

    provider = Provider(fail)
    provider.call_log = [{"stage": "inventory", "status": "ok", "seconds": 0.1,
                          "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}]
    with pytest.raises(AIError) as failure:
        generate_deck(NOTES, provider=provider)
    assert failure.value.code == "timeout"
    assert [call["stage"] for call in failure.value.calls] == ["inventory"]


def test_failed_run_keeps_the_stage_counts_it_reached():
    def fail(stage, data):
        if stage == "draft":
            raise TimeoutError("private notes")

    with pytest.raises(AIError) as failure:
        generate_deck(NOTES, provider=Provider(fail))
    assert failure.value.stats["facts_inventoried"] == 1
    assert failure.value.stats["facts_added_by_audit"] == 1
    assert failure.value.stats["cards_drafted"] == 0


def outcomes(result):
    return sorted(fact["outcome"] for fact in result["facts"])


def test_stats_record_settings_and_what_each_stage_did():
    result = generate_deck(NOTES, provider=Provider())
    stats = result["stats"]
    assert (stats["chunk_size"], stats["batch_size"]) == (CHUNK_SIZE, BATCH_SIZE)
    assert stats["temperature"] == MODEL_TEMPERATURE
    assert stats["prompt_sha256"] == prompt_fingerprint()
    assert stats["facts_inventoried"] == 1
    assert stats["facts_added_by_audit"] == 1
    assert stats["facts_removed_by_audit"] == 0
    assert (stats["cards_drafted"], stats["cards_reviewed"]) == (2, 2)
    assert (stats["cards_failed_checks"], stats["repair_requests"]) == (0, 0)
    assert outcomes(result) == ["covered", "covered"]


def test_audit_removal_is_counted_and_the_fact_is_kept_for_inspection():
    def misread(stage, data):
        if stage == "inventory":
            return {"facts": [{"text": "One address stores four bytes.", "source": NOTES}]}

    result = generate_deck(NOTES, provider=Provider(misread))
    assert result["stats"]["facts_removed_by_audit"] == 1
    assert result["stats"]["facts_added_by_audit"] == 2
    assert outcomes(result) == ["audit_removed", "covered", "covered"]
    [removed] = [fact for fact in result["facts"] if fact["outcome"] == "audit_removed"]
    assert removed["text"] == "One address stores four bytes."
    assert removed["fact_id"] is None


def test_quote_outside_the_notes_is_recorded_as_not_found():
    def unsupported(stage, data):
        if stage == "audit_inventory":
            return {"facts": FACTS + [{"text": "Invented claim", "source": "Not in notes"}]}

    result = generate_deck(NOTES, provider=Provider(unsupported))
    assert outcomes(result) == ["covered", "covered", "quote_not_found"]


def test_card_limit_and_missing_cards_have_their_own_outcomes():
    assert outcomes(generate_deck(NOTES, 1, provider=Provider())) == ["covered", "cut_by_limit"]
    empty = Provider(lambda stage, data: {"cards": []} if stage in {"review", "repair"} else None)
    assert outcomes(generate_deck(NOTES, provider=empty)) == ["no_card", "no_card"]


def test_repair_counts_requests_and_recovered_facts():
    def omission(stage, data):
        if stage == "review":
            fact = data["facts"][0]
            return {"cards": [{"front": "What does an address identify?", "back": fact["text"],
                               "fact_ids": [fact["id"]]}]}

    stats = generate_deck(NOTES, provider=Provider(omission))["stats"]
    assert (stats["repair_requests"], stats["facts_repaired"]) == (1, 1)


def test_cards_rejected_by_python_checks_are_counted():
    def invalid(stage, data):
        if stage in {"review", "repair"}:
            return {"cards": [{"front": "Same statement", "back": "Same statement", "fact_ids": ["S1F1"]}]}

    stats = generate_deck(NOTES, provider=Provider(invalid))["stats"]
    assert stats["cards_reviewed"] == 1
    assert stats["cards_failed_checks"] == 2  # one from review, one from repair


def test_conflicting_answers_are_counted():
    def conflict(stage, data):
        if stage == "review":
            return {"cards": [{"front": "How many bytes?", "back": f["text"], "fact_ids": [f["id"]]}
                              for f in data["facts"]]}

    stats = generate_deck(NOTES, provider=Provider(conflict))["stats"]
    assert stats["conflicting_questions"] == 1


def test_retries_and_their_waiting_time_are_counted(monkeypatch):
    monkeypatch.setattr("flashcard_generator.ai.time.sleep", lambda _seconds: None)
    failures = 0

    def unavailable(stage, data):
        nonlocal failures
        if stage == "review" and failures < 2:
            failures += 1
            error = RuntimeError("private")
            error.code = 503
            raise error

    stats = generate_deck(NOTES, provider=Provider(unavailable))["stats"]
    assert (stats["retries"], stats["retry_wait_s"]) == (2, 6)  # waits of 2 s and 4 s


def test_prompt_fingerprint_changes_when_a_prompt_changes(monkeypatch):
    before = prompt_fingerprint()
    assert prompt_fingerprint() == before
    monkeypatch.setitem(STAGE_TASKS, "draft", "A different prompt")
    assert prompt_fingerprint() != before


def test_request_records_thinking_cached_size_finish_reason_and_item_count(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = MagicMock()
    usage = SimpleNamespace(prompt_token_count=30, candidates_token_count=12, thoughts_token_count=5,
                            cached_content_token_count=7, total_token_count=47)
    fake.models.generate_content.return_value = SimpleNamespace(
        parsed=Inventory.model_validate({"facts": FACTS}),
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
        usage_metadata=usage,
        model_version="model-001",
    )
    monkeypatch.setattr("google.genai.Client", MagicMock(return_value=fake))
    provider = GeminiProvider()
    provider.ask("inventory", {"owned_section": NOTES}, Inventory)
    [call] = provider.call_log
    assert (call["thinking_tokens"], call["cached_tokens"]) == (5, 7)
    assert call["input_chars"] > len(NOTES)
    assert (call["items_returned"], call["finish_reason"]) == (2, "STOP")
    assert call["error_code"] is None
    assert provider.model_version == "model-001"
    provider.close()


def test_rejected_output_marks_the_request_as_failed_with_a_safe_code(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    fake = MagicMock()
    fake.models.generate_content.return_value = SimpleNamespace(
        parsed=None, candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")]
    )
    monkeypatch.setattr("google.genai.Client", MagicMock(return_value=fake))
    provider = GeminiProvider()
    with pytest.raises(AIError):
        provider.ask("inventory", {"owned_section": NOTES}, Inventory)
    [call] = provider.call_log
    assert (call["status"], call["error_code"]) == ("error", "truncated_output")
    assert call["finish_reason"] == "MAX_TOKENS"

    fake.models.generate_content.side_effect = RuntimeError("private notes")
    with pytest.raises(RuntimeError):
        provider.ask("draft", {"facts": []}, Inventory)
    assert provider.call_log[-1]["error_code"] == "provider_error"
    assert "private" not in str(provider.call_log)
    provider.close()


def stages(provider):
    return [stage for stage, _ in provider.calls]


def test_default_run_is_the_full_variant():
    result = generate_deck(NOTES, provider=Provider())
    assert result["stats"]["variant"] == "full"


def test_no_audit_uses_the_first_inventory_and_skips_the_audit_request():
    provider = Provider()
    result = generate_deck(NOTES, provider=provider, skip_stages=["audit"])
    assert stages(provider) == ["inventory", "draft", "review"]
    assert result["stats"]["variant"] == "no_audit"
    assert result["stats"]["facts_added_by_audit"] == 0 and result["stats"]["facts_removed_by_audit"] == 0
    assert len(result["cards"]) == 1  # the omission the audit would have recovered stays missing


def test_no_review_uses_the_first_draft_and_skips_the_review_request():
    provider = Provider()
    result = generate_deck(NOTES, provider=provider, skip_stages=["review"])
    assert stages(provider) == ["inventory", "audit_inventory", "draft"]
    assert result["stats"]["variant"] == "no_review"
    assert len(result["cards"]) == 2


def test_no_repair_leaves_uncovered_facts_uncovered():
    def drop_second(stage, data):
        if stage in {"draft", "review"}:
            return {"cards": [{"front": "Which fact is tested by S1F1?", "back": FACTS[0]["text"], "fact_ids": ["S1F1"]}]}

    with_repair = Provider(drop_second)
    generate_deck(NOTES, provider=with_repair)
    assert "repair" in stages(with_repair)

    without = Provider(drop_second)
    result = generate_deck(NOTES, provider=without, skip_stages=["repair"])
    assert "repair" not in stages(without)
    assert result["stats"]["variant"] == "no_repair"
    assert len(result["coverage"]["uncovered"]) == 1


def test_variant_names_every_skipped_stage_in_a_fixed_order():
    result = generate_deck(NOTES, provider=Provider(), skip_stages=["repair", "audit", "review"])
    assert result["stats"]["variant"] == "no_audit+review+repair"


def test_unknown_stage_is_rejected_and_inventory_cannot_be_skipped():
    for bad in (["inventory"], ["draft"], ["banana"]):
        with pytest.raises(ValueError):
            generate_deck(NOTES, provider=Provider(), skip_stages=bad)
