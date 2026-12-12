"""Offline compatibility checks for the external Engine adapters."""

import asyncio
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import httpx
from mortis_engine.review import engine
from runtime_helpers import REVIEW_CONNECTION as CONNECTION
from runtime_helpers import REVIEW_CREDENTIALS as CREDENTIALS
from runtime_helpers import REVIEW_OPTIONS as OPTIONS
from runtime_helpers import review_plan as plan
from test_llm_http import request, result

from code_mortis.core import analysis
from code_mortis.core.security import digest
from code_mortis.integrations import llm


class ExternalEngineAdapterTests(TestCase):
    def test_saved_cache_key_option_does_not_change_the_review_request(self):
        connection = {**CONNECTION, "protocol": "openai-responses"}
        expected = engine.prepare_batches(plan(), connection, OPTIONS, dict(CREDENTIALS))[0]
        for key in ("prompt_cache_key", "prompt_cache_key.value"):
            with self.subTest(key=key):
                saved = {**connection, "options": {"extra_body": {key: "saved-affinity"}}}
                # The Engine manages the cache key; the review prepares its requests without the saved one.
                batches = engine.prepare_batches(plan(), llm.engine_connection(saved, preserve_cache_key_budget=True),
                                                 OPTIONS, dict(CREDENTIALS))
                self.assertEqual([(llm.input_fingerprint(batch.request), batch.error) for batch in batches],
                                 [(llm.input_fingerprint(expected.request), None)])
                self.assertEqual(saved["options"]["extra_body"], {key: "saved-affinity"})

    def test_responses_cache_key_uses_session_affinity_for_engine_workflows(self):
        protocol = "openai-responses"
        task = request(session_id="saved-session", max_output_tokens=32)
        options = {"extra_body": {"prompt_cache_key": "saved-affinity", "metadata": {"source": "fixture"}}}
        connection = {**CONNECTION, "protocol": protocol, "base_url": "https://provider.example/v1",
                      "options": options}
        sent = []

        def handle(message):
            sent.append(json.loads(message.content))
            return httpx.Response(200, json=result(protocol))

        async def send(snapshot):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                return await llm.send(snapshot, CREDENTIALS, task, client=client)

        workflow = {**connection, "execution_limits": analysis.EXECUTION_LIMITS}
        config = SimpleNamespace(allow_private_endpoints=False, trusted_endpoint_hosts="")
        with (patch("code_mortis.core.security.settings", return_value=config),
              patch.object(llm, "safe_endpoint", return_value=connection["base_url"]),
              patch.object(llm.engine_http, "safe_endpoint", return_value=connection["base_url"]),
              patch.object(llm.llm_http, "safe_endpoint", return_value=connection["base_url"])):
            self.assertGreater(llm.reservation(workflow, task), 0)
            asyncio.run(send(workflow))
            asyncio.run(send(connection))
        self.assertEqual([body["prompt_cache_key"] for body in sent], [digest(task.session_id), "saved-affinity"])
        self.assertEqual([body["metadata"] for body in sent], [{"source": "fixture"}] * 2)
        self.assertEqual(options["extra_body"]["prompt_cache_key"], "saved-affinity")
