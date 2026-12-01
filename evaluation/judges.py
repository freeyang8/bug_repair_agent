"""DeepEval 裁判：与被评模型同一家（deepseek-chat），temperature=0 压随机性。

api_key 缺省读环境变量 DEEPSEEK_API_KEY（本地走 .env，CI 走 secret）。
"""
from deepeval.models import DeepSeekModel


def makeJudge() -> DeepSeekModel:
    return DeepSeekModel(model="deepseek-chat", temperature=0)
