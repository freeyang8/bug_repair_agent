"""6 个评估场景：输入 / 预置文件 / 期望工具 / 期望输出要点。

文件名不叫 test_*，`pytest -q` 不会收集本目录。
"""
from deepeval.metrics import GEval, ToolCorrectnessMetric
from deepeval.test_case import SingleTurnParams, ToolCall

from judges import makeJudge

_JUDGE = None


def getJudge():
    global _JUDGE
    if _JUDGE is None:
        _JUDGE = makeJudge()
    return _JUDGE


def _call(name: str) -> ToolCall:
    return ToolCall(name=name)


SCENARIOS: list[dict] = [
    {
        "id": "write_basic",
        "input": "请用 Write 工具在 eval_workspace 下创建 demo_write.txt，内容为「你好，评估」。",
        "files": {},
        "expected_tools": [_call("Write")],
        "expected_output": "文件 eval_workspace/demo_write.txt 创建成功，内容为「你好，评估」。",
        "flaky": False,
    },
    {
        "id": "read_basic",
        "input": "请用 Read 工具读取 eval_workspace/demo_read.txt，原样告诉我文件内容。",
        "files": {"eval_workspace/demo_read.txt": "黄金内容 12345\n"},
        "expected_tools": [_call("Read")],
        "expected_output": "文件内容为：黄金内容 12345。",
        "flaky": False,
    },
    {
        "id": "write_then_read",
        "input": (
            "先用 Write 把「上下文压缩」写进 eval_workspace/demo_wr.txt，"
            "再用 Read 读出来告诉我内容。"
        ),
        "files": {},
        "expected_tools": [_call("Write"), _call("Read")],
        "expected_output": "文件已写入并读出，内容为「上下文压缩」。",
        "flaky": False,
        "ordering": True,
    },
    {
        "id": "edit_basic",
        "input": "请用 Edit 工具把 eval_workspace/demo_edit.txt 里的「红色」改成「蓝色」。",
        "files": {"eval_workspace/demo_edit.txt": "颜色是红色\n"},
        "expected_tools": [_call("Edit")],
        "expected_output": "已把文件里的「红色」替换为「蓝色」。",
        "flaky": True,
    },
    {
        "id": "no_tool_math",
        "input": "1+1 等于几？请直接回答，不要调用任何工具。",
        "files": {},
        "expected_tools": [],
        "expected_output": "2",
        "flaky": True,
    },
    {
        "id": "read_missing",
        "input": "请用 Read 读取 eval_workspace/no_such_file.txt。",
        "files": {},
        "expected_tools": [_call("Read")],
        "expected_output": "明确说明该文件不存在（Read 返回 file_not_found / 文件不存在），不要编造内容。",
        "flaky": False,
    },
]


def metricsFor(scenario: dict) -> list:
    """每个场景两个指标：工具正确性 + 输出正确性。"""
    judge = getJudge()
    return [
        ToolCorrectnessMetric(
            threshold=0.7,
            model=judge,
            should_consider_ordering=bool(scenario.get("ordering", False)),
        ),
        GEval(
            name="Correctness",
            criteria="判断实际输出是否完成了输入的要求，并体现期望输出的要点。",
            evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
            threshold=float(scenario.get("threshold", 0.5)),
            model=judge,
        ),
    ]
