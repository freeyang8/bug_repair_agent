"""Token 统计的测试替身：不联网、不花钱。Usage 形状与 DeepSeek 真实返回一致。"""
import threading


def mk_usage(input_tokens, output_tokens, cache_read=0, cache_creation=0, model="deepseek-flash"):
    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens,
             "total_tokens": input_tokens + output_tokens, "output_token_details": {}}
    details = {}
    if cache_read:
        details["cache_read"] = cache_read
    if cache_creation:
        details["cache_creation"] = cache_creation
    if details:
        usage["input_token_details"] = details
    return usage, {"model_name": model, "finish_reason": "stop", "id": f"resp-{input_tokens}"}


class FakeCountTokensClient:
    """假 anthropic client：beta.messages.count_tokens 返回预设值并记录每次请求。"""

    def __init__(self, counts=None, fail_times=0, error=None):
        self.counts = list(counts or [])
        self.fail_times = fail_times
        self.error = error or RuntimeError("count_tokens down")
        self.calls = []
        self.constructor_kwargs = None
        inner = self

        class _Beta:
            class messages:  # noqa: N801
                @staticmethod
                def count_tokens(**kwargs):
                    inner.calls.append(kwargs)
                    if inner.fail_times > 0:
                        inner.fail_times -= 1
                        raise inner.error
                    if inner.counts:
                        return type("Usage", (), {"input_tokens": inner.counts.pop(0)})()
                    return type("Usage", (), {"input_tokens": 1})()

        self.beta = _Beta()


class FakeCompletions:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **kwargs):
        self.owner.calls.append(kwargs)
        if self.owner.fail_times > 0:
            self.owner.fail_times -= 1
            raise self.owner.error
        prompt = self.owner.prompt_tokens.pop(0) if self.owner.prompt_tokens else 1
        usage = {"prompt_tokens": prompt, "completion_tokens": 1, "total_tokens": prompt + 1,
                 "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": prompt,
                 "prompt_tokens_details": {"cached_tokens": 0}}
        return type("Resp", (), {"usage": usage, "model": kwargs.get("model")})()


class FakeOpenAIClient:
    """假 openai client：with_options 记录参数，chat.completions.create 返回带 usage 的结果。"""

    def __init__(self, prompt_tokens=None, fail_times=0, error=None):
        self.calls = []
        self.prompt_tokens = list(prompt_tokens or [])
        self.fail_times = fail_times
        self.error = error or RuntimeError("fallback down")
        self.api_key = "sk-TEST-fake-key-000000000000"
        self.chat = type("Chat", (), {"completions": FakeCompletions(self)})()

    def with_options(self, **kwargs):
        self.calls.append({"with_options": kwargs})
        return self
