"""DeepEval 入口：deepeval test run evaluation/eval_agent.py

文件名不带 test_ 前缀，`pytest -q` 不会收集它；显式传文件时 deepeval 照常跑。
"""
import pytest
from deepeval import assert_test
from deepeval.test_case import LLMTestCase

from harness import run_agent, seed_file, workspace
from scenarios import SCENARIOS, metricsFor


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[item["id"] for item in SCENARIOS])
def test_agent_scenario(scenario):
    with workspace():
        for path, content in (scenario.get("files") or {}).items():
            seed_file(path, content)

        reply, tools_called = run_agent(f"eval-{scenario['id']}", scenario["input"])

        test_case = LLMTestCase(
            input=scenario["input"],
            actual_output=reply,
            expected_output=scenario["expected_output"],
            tools_called=tools_called,
            expected_tools=scenario["expected_tools"],
            flaky=scenario.get("flaky", False),
        )
        assert_test(test_case, metricsFor(scenario))
