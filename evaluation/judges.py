"""DeepEval 裁判：与被评模型同一家（deepseek-flash），temperature=0 压随机性。

模型名显式写 deepseek-flash，不走 deepseek-chat 这种已退役的请求别名。
api_key 缺省读环境变量 DEEPSEEK_API_KEY（本地走 .env，CI 走 secret）。
"""
from deepeval.models import DeepSeekModel

JUDGE_MODEL = "deepseek-flash"


def makeJudge() -> DeepSeekModel:
    return DeepSeekModel(model=JUDGE_MODEL, temperature=0)
