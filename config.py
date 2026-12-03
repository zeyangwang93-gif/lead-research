import os
from dotenv import load_dotenv

if os.getenv("LEAD_RESEARCH_WEB_UI") != "1":
    load_dotenv()

PROVIDER = os.getenv("LLM_PROVIDER", "anthropic")  # anthropic | openai_compat
MODEL = os.getenv("LLM_MODEL", "claude-sonnet-5-5")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL") or None
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0"))  # 越低输出越稳定

MAX_PAGES = int(os.getenv("MAX_PAGES", "5"))
MAX_CHARS_PER_PAGE = int(os.getenv("MAX_CHARS_PER_PAGE", "4000"))
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "15"))
USER_AGENT = "Mozilla/5.0 (compatible; LeadResearchBot/0.1)"
ROBOTS_AGENT = "LeadResearchBot"
FETCH_RETRIES = int(os.getenv("FETCH_RETRIES", "2"))
LLM_RETRIES = int(os.getenv("LLM_RETRIES", "2"))  # 模型输出解析失败后的重试次数（不含第一次调用）

PRICE_INPUT = float(os.getenv("PRICE_INPUT_PER_MTOK", "0"))
PRICE_OUTPUT = float(os.getenv("PRICE_OUTPUT_PER_MTOK", "0"))


def estimate_cost(input_tokens: int, output_tokens: int) -> float:
    return round((input_tokens * PRICE_INPUT + output_tokens * PRICE_OUTPUT) / 1_000_000, 6)

# 候选公司发现（模块 A）
SEARCH_PROVIDER = os.getenv("SEARCH_PROVIDER", "tavily")  # 以后换搜索服务只改这里和 search.py
SEARCH_MAX_RESULTS = int(os.getenv("SEARCH_MAX_RESULTS", "10"))
DISCOVER_NUM_QUERIES = int(os.getenv("DISCOVER_NUM_QUERIES", "20"))
